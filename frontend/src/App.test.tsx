import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { summarizeRequestLogs } from "./dashboard";
import type { CodexUsageSnapshot, OAuthAccountsSnapshot, RequestLogItem } from "./types";

// 管理接口的最小配置响应，保证 App 初始化时不会访问真实后端。
const adminConfig = {
  server: { host: "127.0.0.1", port: 1219 },
  api: { local_api_key_configured: false },
  codex: {
    default_model: "gpt-5.5",
    available_models: ["gpt-5.5"],
    reasoning_effort: "medium",
    timeout_seconds: 120,
    include_reasoning: true,
    fast_mode: true,
    model_request_defaults: {
      "gpt-5.5": { reasoning_effort: "medium", fast_mode: true }
    },
    uses_legacy_request_defaults: false
  },
  usage: { enabled: true, path: ".codex-usage/usage.jsonl" },
  auth: { import_auth_path: "~/.codex/auth.json" },
  config_path: "config.yaml"
};

// 管理台 health 响应用于驱动左侧中文服务状态和配置页运行详情。
const adminHealth = {
  server: {
    api: "http://127.0.0.1:1219/v1",
    console: "http://127.0.0.1:1219/ui"
  },
  oauth: { available: true, expired: false },
  usage: { enabled: true, writable: true, path: ".codex-usage/usage.jsonl" },
  ui: { built: true },
  codex: { client_version: "0.136.0" }
};

// 模型目录测试数据模拟 Codex CLI 返回的动态模型和各自 effort 支持范围。
const adminModelCatalog = {
  models: [
    {
      id: "gpt-5.5",
      display_name: "gpt-5.5",
      default_reasoning_effort: "medium",
      supported_reasoning_efforts: ["medium", "high"],
      source: "cli"
    },
    {
      id: "gpt-5.6-mini",
      display_name: "gpt-5.6-mini",
      default_reasoning_effort: "low",
      supported_reasoning_efforts: ["low"],
      source: "cli"
    }
  ],
  effective_default_model: "gpt-5.5",
  cache_state: "fresh",
  source: "cli"
};

// 额度状态测试数据模拟 Codex usage backend 返回的脱敏摘要。
const codexUsageStatus: CodexUsageSnapshot = {
  planType: "pro",
  rateLimit: {
    allowed: true,
    limitReached: false,
    windows: [
      {
        label: "5h",
        kind: "primary",
        usedPercent: 33,
        remainingPercent: 67,
        limitWindowSeconds: 18000,
        resetAfterSeconds: 1200,
        resetAt: 1783814968
      },
      {
        label: "Weekly",
        kind: "secondary",
        usedPercent: 21,
        remainingPercent: 79,
        limitWindowSeconds: 604800,
        resetAfterSeconds: 580000,
        resetAt: 1784370805
      }
    ]
  },
  additionalRateLimits: [
    {
      limitName: "GPT-5.3-Codex-Spark",
      meteredFeature: "codex_spark",
      rateLimit: {
        allowed: true,
        limitReached: false,
        windows: [
          {
            label: "5h",
            kind: "primary",
            usedPercent: 0,
            remainingPercent: 100,
            limitWindowSeconds: 18000,
            resetAfterSeconds: 18000,
            resetAt: 1783817589
          }
        ]
      }
    }
  ],
  credits: { hasCredits: false, unlimited: false, overageLimitReached: false, balance: "0" }
};

// OAuth 账号页测试数据覆盖权重、主额度重置时间和账号编辑操作。
const oauthAccountsStatus: OAuthAccountsSnapshot = {
  dispatchRevision: 4,
  accounts: [
    {
      key: "account-a",
      alias: "账号 A",
      enabled: true,
      source: "codex-cli",
      maxConcurrency: null,
      currentConcurrency: 2,
      status: "available",
      lastError: null,
      usage: codexUsageStatus,
      weight: 0.00338,
      estimatedShare: 1,
      nextRefreshAt: 1783815000,
      lastSuccessfulRefreshAt: 1783814500,
      usageStale: false,
      usageRefreshing: false
    }
  ],
  dispatchMode: "multi",
  singleAccountKey: null,
  globalCurrentConcurrency: 2,
  globalMaxConcurrency: null,
  waitingQueueSize: 3
};

// 看板测试用的请求日志，模拟后端 /admin/requests 返回值。
const requestLogItems = [
  {
    id: "req_dashboard_2",
    timestamp: "2026-06-16T08:02:00.000Z",
    method: "POST",
    path: "/v1/chat/completions",
    model: "gpt-5.5",
    status_code: 200,
    duration_ms: 2000,
    usage: { total: 40, input: 20, cached: 5, output: 15, reasoning: 4 },
    request_id: "resp_2",
    error: null,
    stream: true,
    reasoning_effort: "high",
    fast_mode: true,
    service_tier: "priority"
  },
  {
    id: "req_dashboard_1",
    timestamp: "2026-06-16T08:01:00.000Z",
    method: "POST",
    path: "/v1/responses",
    model: "gpt-5.5",
    status_code: 200,
    duration_ms: 1000,
    usage: { total: 20, input: 12, cached: 2, output: 8, reasoning: 1 },
    request_id: "resp_1",
    error: null,
    stream: false,
    reasoning_effort: "medium",
    fast_mode: false,
    service_tier: null,
    account_key: "account-a",
    account_alias: "owner@example.com",
    client_ip: "127.0.0.1"
  }
];

// 账号菜单和系统原生下拉框的交互不同，按用户可见的选项选择账号。
function chooseAccount(control: HTMLElement, name: RegExp) {
  fireEvent.click(control);
  fireEvent.click(screen.getByRole("option", { name }));
}

const loggedIn = [
  { key: "account-a", alias: "owner@example.com", plan: "plus" },
  { key: "account-b", alias: "owner@example.com", plan: "pro" }
];

describe("App theme mode", () => {
  let capturedRequests: Array<{ url: string; method: string; body?: unknown }> = [];
  let healthEndpointAvailable = true;
  let modelEndpointAvailable = true;
  let healthResponse = adminHealth;
  let modelCatalogResponse = adminModelCatalog;
  let requestLogsResponse: RequestLogItem[] = requestLogItems;
  let logAccounts = loggedIn;
  let oauthLoginStartResponse: Record<string, unknown> | null = null;
  let oauthActiveLoginResponse: Record<string, unknown> | null = null;
  let oauthAccountsResponse = oauthAccountsStatus;
  let oauthAccountsRefreshResponse = oauthAccountsStatus;

  beforeEach(() => {
    capturedRequests = [];
    healthEndpointAvailable = true;
    modelEndpointAvailable = true;
    healthResponse = { ...adminHealth, oauth: { ...adminHealth.oauth } };
    modelCatalogResponse = adminModelCatalog;
    requestLogsResponse = requestLogItems;
    logAccounts = loggedIn;
    oauthLoginStartResponse = null;
    oauthActiveLoginResponse = null;
    oauthAccountsResponse = oauthAccountsStatus;
    oauthAccountsRefreshResponse = oauthAccountsStatus;

    // 用内存版 localStorage 规避 jsdom 在当前环境里的存储实现差异。
    const memoryStorage = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => memoryStorage.get(key) ?? null,
      setItem: (key: string, value: string) => memoryStorage.set(key, value),
      removeItem: (key: string) => memoryStorage.delete(key),
      clear: () => memoryStorage.clear()
    });

    // 每个用例都从干净主题开始，避免状态互相污染。
    document.documentElement.removeAttribute("data-theme");

    // 模拟系统偏好为浅色，确保默认主题判断稳定。
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockReturnValue({
        matches: false,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn()
      })
    });

    // App 首次渲染会读取管理接口，这里按路径返回 fake 数据。
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const capturedRequest: { url: string; method: string; body?: unknown } = { url, method };
        if (init?.body) {
          // 记录前端发出的 JSON body，便于断言聊天和配置保存参数。
          capturedRequest.body = JSON.parse(String(init.body));
        }
        capturedRequests.push(capturedRequest);
        if (url.startsWith("/admin/dashboard")) {
          const params = new URL(url, "http://test").searchParams;
          return new Response(
            JSON.stringify(
              summarizeRequestLogs(requestLogItems, {
                preset: (params.get("range") || "today") as "today" | "week" | "month" | "all" | "recent",
                recentDays: Number(params.get("recent_days") || 7),
                now: new Date("2026-06-16T12:00:00Z")
              })
            ),
            { status: 200 }
          );
        }
        if (url === "/admin/requests/statistics") {
          // 同名账号按键区分，默认的第一个账号只有周额度。
          const start = new Date(2026, 11, 25, 10).getTime() / 1000;
          const short = {
            minutes: 300, start_at: start, end_at: start + 18000, requests: 1, successes: 1,
            reported: 1, usage: { total: 173048, input: 172215, output: 833, cached: 0, reasoning: 150 },
            estimate_pp: null, estimated: 0, observed_pp: 5
          };
          const previous = { ...short, start_at: start - 86400, end_at: start - 68400,
            requests: 3, successes: 2, estimate_pp: 0.0125, estimated: 1 };
          const week = { ...short, minutes: 10080, start_at: start - 432000, end_at: start + 172800,
            observed_pp: 0, usage: null, reported: 0 };
          return Response.json({ as_of: start + 9000, accounts: [
            { key: "account-b", alias: "owner@example.com", plan: "pro", cycles: [week] },
            { key: "account-a", alias: "owner@example.com", plan: "plus", cycles: [previous, short, week] },
            { key: "account-c", alias: "新账号", plan: null, cycles: [] }
          ] });
        }
        // 原请求不在当前分页内，只能从按编号回查的接口取得。
        if (url === "/admin/requests/req_dashboard_1/binding-failures") {
          return Response.json({ items: [{
            account_key: "account-b", failed_at: new Date(2026, 11, 30, 10, 2, 3).getTime() / 1000,
            reason: "locked", entry: {
              ...requestLogItems[1], id: "req_source", account_key: "account-b", request_id: "resp_source",
              binding: {
                previous: "none", input_keys: 0, matched: 0, expired: 0, failed_keys: 0, lookup: "new",
                blocked: null, output_reasoning: true, output_keys: 2, has_response_id: true,
                write: "failed", write_error: "locked", evidence_saved: true, rebuilt: false
              }
            }
          }] });
        }
        if (url.endsWith("/binding-failures")) return Response.json({ items: [] });
        if (url.startsWith("/admin/requests")) {
          const limit = new URL(url, "http://test").searchParams.get("limit") || "1000";
          const items = limit === "all" ? requestLogsResponse : requestLogsResponse.slice(0, Number(limit));
          return new Response(JSON.stringify({ items, accounts: logAccounts, cursor: "logs:1", delta: false }), { status: 200 });
        }
        if (url === "/admin/health") {
          if (!healthEndpointAvailable) {
            return new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
          }
          return new Response(JSON.stringify(healthResponse), { status: 200 });
        }
        if (url === "/admin/connections") {
          return new Response(JSON.stringify({
            listenHost: "127.0.0.1", port: 1219, local: null, localNote: "测试连接页入口",
            lan: null, lanNote: "当前仅允许本机连接，尚未开放局域网监听。"
          }), { status: 200 });
        }
        if (url.startsWith("/admin/models")) {
          if (!modelEndpointAvailable) {
            return new Response(JSON.stringify({ detail: "catalog unavailable" }), { status: 503 });
          }
          return new Response(JSON.stringify(modelCatalogResponse), { status: 200 });
        }
        if (url === "/admin/codex/usage") {
          return new Response(JSON.stringify(codexUsageStatus), { status: 200 });
        }
        if (url === "/admin/oauth/accounts") {
          return new Response(JSON.stringify(oauthAccountsResponse), { status: 200 });
        }
        if (url === "/admin/oauth/accounts/refresh" && method === "POST") {
          return new Response(JSON.stringify(oauthAccountsRefreshResponse), { status: 200 });
        }
        if (url === "/admin/oauth/accounts/account-a/refresh" && method === "POST") {
          return Response.json(oauthAccountsRefreshResponse);
        }
        if (url === "/admin/oauth/accounts/account-a/activation-history") {
          return Response.json({ items: [{
            timestamp: 1783814500, before: true, after: false, source: "dispatch_single", clientIp: "127.0.0.1"
          }] });
        }
        if (url === "/admin/oauth/accounts/account-a/models/refresh" && method === "POST") {
          return new Response(JSON.stringify(oauthAccountsRefreshResponse), { status: 200 });
        }
        if (url === "/admin/oauth/accounts/account-a" && method === "PATCH") {
          return new Response(JSON.stringify(oauthAccountsResponse), { status: 200 });
        }
        if (url === "/admin/oauth/login/active") {
          return new Response(JSON.stringify({ session: oauthActiveLoginResponse }), { status: 200 });
        }
        if (url === "/admin/oauth/dispatch" && method === "PUT") {
          return new Response(JSON.stringify({ ...oauthAccountsStatus, dispatchMode: "single", singleAccountKey: "account-a" }), {
            status: 200
          });
        }
        if (url === "/admin/oauth/login" && method === "POST" && oauthLoginStartResponse) {
          return new Response(JSON.stringify(oauthLoginStartResponse), { status: 200 });
        }
        if (url.startsWith("/admin/oauth/login/") && method === "DELETE" && oauthActiveLoginResponse) {
          oauthActiveLoginResponse = {
            ...oauthActiveLoginResponse,
            status: "cancelled",
            message: "登录已取消"
          };
          return new Response(JSON.stringify(oauthActiveLoginResponse), { status: 200 });
        }
        if (url.startsWith("/admin/oauth/login/") && oauthActiveLoginResponse) {
          return new Response(JSON.stringify(oauthActiveLoginResponse), { status: 200 });
        }
        if (url === "/v1/chat/completions") {
          const streamBody =
            'data: {"choices":[{"delta":{"content":"```python\\nprint(1)\\n```"}}],"usage":null}\n\n' +
            "data: [DONE]\n\n";
          return new Response(streamBody, { status: 200, headers: { "Content-Type": "text/event-stream" } });
        }
        if (url === "/admin/config" && method === "PATCH") {
          return new Response(JSON.stringify({ restart_required: true }), { status: 200 });
        }
        if (url === "/admin/auth/reload" && method === "POST") {
          return new Response(JSON.stringify({ oauth: { available: true, expired: false, reloaded: true } }), {
            status: 200
          });
        }
        return new Response(JSON.stringify(adminConfig), { status: 200 });
      })
    );
  });

  afterEach(() => {
    // 清理 DOM 和 Vitest stub，保证后续测试不继承主题或 fetch。
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("toggles between light and dark mode and persists the choice", async () => {
    // 渲染后应按系统浅色偏好设置根节点主题。
    render(<App />);
    expect(document.documentElement.dataset.theme).toBe("light");

    // 点击主题按钮后应切换到深色并写入 localStorage。
    fireEvent.click(await screen.findByRole("button", { name: "切换到深色模式" }));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(localStorage.getItem("codex-console-theme")).toBe("dark");

    // 切换后按钮的无障碍名称也应反映下一步动作。
    expect(screen.getByRole("button", { name: "切换到浅色模式" })).toBeTruthy();
  });

  it("shows dashboard metrics from recent request logs", async () => {
    // 默认首页应是 API Service 用量中心，切到全部范围后展示历史请求概览。
    render(<App />);

    expect(await screen.findByRole("heading", { name: "Codex API Service Usage" })).toBeTruthy();
    expect(await screen.findByText(window.location.host)).toBeTruthy();
    expect(await screen.findByText("服务状态")).toBeTruthy();
    expect((await screen.findAllByText("正常")).length).toBeGreaterThan(0);
    expect(screen.queryByText("OAuth ready")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "全部" }));
    expect(await screen.findByText("总 tokens")).toBeTruthy();
    expect((await screen.findAllByText("60")).length).toBeGreaterThan(0);
    expect(await screen.findByText("100%")).toBeTruthy();
    expect(await screen.findByRole("heading", { name: "时间分布" })).toBeTruthy();
    expect(await screen.findByRole("heading", { name: "模型分布" })).toBeTruthy();
    expect(await screen.findByLabelText("06/16 · 60 tokens · 输入 32 · 输出 23 · 2 次成功请求")).toBeTruthy();
    expect(await screen.findByText("总 60 tokens")).toBeTruthy();
    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/dashboard?range=all&recent_days=7")).toBe(true);
    });
    expect(capturedRequests.some((request) => request.url.startsWith("/admin/requests"))).toBe(false);
  });

  it("opens connection ports from the sidebar", async () => {
    // 新页面仅在用户进入时读取连接地址，不增加其他页面的启动请求。
    render(<App />);
    const navigation = await screen.findByRole("button", { name: "连接端口" });
    expect(capturedRequests.some((request) => request.url === "/admin/connections")).toBe(false);
    fireEvent.click(navigation);
    expect(await screen.findByRole("heading", { name: "连接端口" })).toBeTruthy();
    expect(await screen.findByText("测试连接页入口")).toBeTruthy();
    expect(capturedRequests.some((request) => request.url === "/admin/connections")).toBe(true);
  });

  it("moves detailed runtime status to the config page", async () => {
    // 左侧只保留中文汇总，完整运行状态集中放到配置页便于理解。
    render(<App />);
    expect(await screen.findByText("服务状态")).toBeTruthy();
    expect(screen.queryByText("OAuth ready")).toBeNull();

    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    expect(await screen.findByRole("heading", { name: "运行状态" })).toBeTruthy();
    expect(await screen.findByText("登录：已检测到")).toBeTruthy();
    expect(await screen.findByText("请求：按模型配置")).toBeTruthy();
    expect(await screen.findByText("用量：正常")).toBeTruthy();
    expect(await screen.findByText("CLI：0.136.0")).toBeTruthy();
  });

  it("shows attention when the OAuth token file is expired", async () => {
    // token 文件存在但已过期时，状态区不能继续展示为正常。
    healthResponse = { ...adminHealth, oauth: { available: true, expired: true } };
    render(<App />);

    expect(await screen.findByText("需要检查")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    expect(await screen.findByText("登录：已过期")).toBeTruthy();
  });

  it("syncs the latest Codex login from the config page", async () => {
    // Web 控制台应提供手动同步入口，用于本服务缓存旧 OAuth token 的场景。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    fireEvent.click(await screen.findByRole("button", { name: "同步 Codex 登录" }));

    await waitFor(() => {
      expect(
        capturedRequests.some((request) => request.url === "/admin/auth/reload" && request.method === "POST")
      ).toBe(true);
    });
    expect(await screen.findByText("已同步 Codex 登录")).toBeTruthy();
  });

  it("shows restart guidance when the runtime health endpoint is unavailable", async () => {
    // 旧后端没有 /admin/health 时，应明确提示重启服务，而不是一直显示读取中。
    healthEndpointAvailable = false;
    render(<App />);

    expect(await screen.findByText("需要更新")).toBeTruthy();
    expect(await screen.findByText("运行状态接口不可用，请重启服务")).toBeTruthy();

    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    expect(await screen.findByText("登录：未读取")).toBeTruthy();
    expect(await screen.findByText("用量：未读取")).toBeTruthy();
    expect(await screen.findByText("CLI：未读取")).toBeTruthy();
  });

  it("renders streamed markdown code blocks with a copy action", async () => {
    // 聊天输出包含代码块时，应渲染为 code/pre，而不是普通段落文本。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "聊天" }));
    fireEvent.change(screen.getByPlaceholderText("输入消息..."), { target: { value: "code please" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByText("print(1)", { selector: "code" })).toBeTruthy();
    expect(await screen.findByRole("button", { name: "复制代码" })).toBeTruthy();
  });

  it("sends the selected fast mode with chat requests", async () => {
    // 聊天页的 fast 开关默认来自管理配置，用户可以临时关闭本次请求。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "聊天" }));
    const fastToggle = (await screen.findByRole("checkbox", { name: "快速模式" })) as HTMLInputElement;
    expect(fastToggle.checked).toBe(true);

    // 关闭 fast 后发送消息，fetch body 中应包含 fast_mode=false。
    fireEvent.click(fastToggle);
    fireEvent.change(screen.getByPlaceholderText("输入消息..."), { target: { value: "hello" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => {
      const chatRequest = capturedRequests.find((request) => request.url === "/v1/chat/completions");
      expect(chatRequest?.body).toMatchObject({ fast_mode: false });
    });
  });

  it("sends a chat message with Enter", async () => {
    // 普通 Enter 应直接发送当前消息。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "聊天" }));
    const composer = screen.getByPlaceholderText("输入消息...");
    fireEvent.change(composer, { target: { value: "enter message" } });
    fireEvent.keyDown(composer, { key: "Enter" });

    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/v1/chat/completions")).toBe(true);
    });
  });

  it("keeps Shift+Enter for multiline chat input", async () => {
    // Shift+Enter 只用于换行，不能触发聊天请求。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "聊天" }));
    const composer = screen.getByPlaceholderText("输入消息...");
    fireEvent.change(composer, { target: { value: "multiline" } });
    fireEvent.keyDown(composer, { key: "Enter", shiftKey: true });

    expect(capturedRequests.some((request) => request.url === "/v1/chat/completions")).toBe(false);
  });

  it("does not send while an input method is composing", async () => {
    // 中文等输入法确认候选词时，Enter 不能误触发发送。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "聊天" }));
    const composer = screen.getByPlaceholderText("输入消息...");
    fireEvent.change(composer, { target: { value: "输入中" } });
    fireEvent.keyDown(composer, { key: "Enter", isComposing: true });

    expect(capturedRequests.some((request) => request.url === "/v1/chat/completions")).toBe(false);
  });

  it("saves model defaults from the independent model config page", async () => {
    // 独立模型配置页保存完整非默认覆盖映射。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "模型配置" }));
    const defaultFastToggle = (await screen.findByRole("checkbox", { name: "gpt-5.5 快速模式" })) as HTMLInputElement;
    expect(defaultFastToggle.checked).toBe(true);

    // 恢复固定默认后保存，映射中不应保留该模型。
    fireEvent.click(defaultFastToggle);
    fireEvent.click(screen.getByRole("button", { name: "保存模型配置" }));

    await waitFor(() => {
      const patchRequest = capturedRequests.find(
        (request) => request.url === "/admin/config" && request.method === "PATCH"
      );
      expect(patchRequest?.body).toEqual({ codex: { model_request_defaults: {} } });
      expect(patchRequest?.body).not.toHaveProperty("api");
    });
  });

  it("uses the dynamic model catalog for independent model effort choices", async () => {
    // 模型配置页为每个目录模型展示独立 effort 选项。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "模型配置" }));

    const effortSelect = (await screen.findByLabelText("gpt-5.5 Effort")) as HTMLSelectElement;
    expect([...effortSelect.options].map((option) => option.value)).toEqual(["medium", "high"]);
    expect(await screen.findByLabelText("gpt-5.6-mini Effort")).toBeTruthy();
  });

  it("shows only primary quota until the account detail drawer opens", async () => {
    // 主页面保持紧凑，额外模型额度只在点击主额度后的右侧抽屉展示。
    render(<App />);

    const navButtons = await screen.findAllByRole("button");
    const modelConfigIndex = navButtons.findIndex((button) => button.textContent === "模型配置");
    const usageStatusIndex = navButtons.findIndex((button) => button.textContent === "额度状态");
    expect(modelConfigIndex).toBeGreaterThan(-1);
    expect(usageStatusIndex).toBe(modelConfigIndex + 1);

    fireEvent.click(screen.getByRole("button", { name: "额度状态" }));

    expect(await screen.findByRole("heading", { name: "额度状态" })).toBeTruthy();
    expect(await screen.findByText("Pro")).toBeTruthy();
    expect((await screen.findAllByText("5h 剩余")).length).toBeGreaterThan(0);
    expect(await screen.findByText("67%")).toBeTruthy();
    expect((await screen.findAllByText("Weekly 剩余")).length).toBeGreaterThan(0);
    expect(await screen.findByText("79%")).toBeTruthy();
    expect(screen.queryByText("GPT-5.3-Codex-Spark")).toBeNull();

    const primaryQuota = await screen.findByRole("button", { name: "查看 账号 A Codex 主额度详情" });
    fireEvent.click(primaryQuota);

    expect(await screen.findByRole("dialog", { name: "额度详情" })).toBeTruthy();
    expect(await screen.findByText("GPT-5.3-Codex-Spark")).toBeTruthy();
    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/codex/usage")).toBe(true);
    });
  });

  it.each(["额度状态", "OAuth 账号"])("closes the quota detail drawer from %s by button, backdrop and Escape", async (page) => {
    // 额度详情沿用右滑抽屉的三种关闭方式，避免用户被困在遮罩层中。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: page }));
    const primaryQuota = await screen.findByRole("button", { name: page === "额度状态" ? "查看 账号 A Codex 主额度详情" : "账号 A" });

    fireEvent.click(primaryQuota);
    fireEvent.click(await screen.findByRole("button", { name: "关闭额度详情" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull());

    fireEvent.click(primaryQuota);
    fireEvent.mouseDown(await screen.findByTestId("quota-detail-drawer-backdrop"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull());

    fireEvent.click(primaryQuota);
    await screen.findByRole("dialog", { name: "额度详情" });
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull());
  });

  it("uses the same quota detail drawer for the single-account fallback", async () => {
    // 没有多账号额度时，兼容数据源也只在主页面展示主额度。
    oauthAccountsResponse = { ...oauthAccountsStatus, accounts: [] };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "额度状态" }));

    const primaryQuota = await screen.findByRole("button", {
      name: "查看 当前 Codex 账号 Codex 主额度详情"
    });
    expect(screen.queryByText("GPT-5.3-Codex-Spark")).toBeNull();

    fireEvent.click(primaryQuota);

    expect(await screen.findByRole("dialog", { name: "额度详情" })).toBeTruthy();
    expect(await screen.findByText("GPT-5.3-Codex-Spark")).toBeTruthy();
  });

  it.each(["OAuth 账号", "额度状态"])("shows weekly weight units in the %s drawer", async (page) => {
    // 权重明细按窗口时长匹配，顺序相反也不能把 Weekly 的限制标到 5h 或附加额度上。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: [{
        ...oauthAccountsStatus.accounts[0],
        weightWindows: [
          { limitWindowSeconds: 604800, capacity: 1, ratePerMinute: 0.0001234, limiting: true },
          { limitWindowSeconds: 18000, capacity: 0.25, ratePerMinute: 0.0005, limiting: false }
        ]
      }]
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: page }));
    const name = page === "额度状态" ? "查看 账号 A Codex 主额度详情" : "账号 A";
    fireEvent.click(await screen.findByRole("button", { name }));
    const drawer = within(await screen.findByRole("dialog", { name: "额度详情" }));
    expect(drawer.getByText("满额系数 0.25 · 折合周额度 16.75%")).toBeTruthy();
    expect(drawer.getByText("满额系数 1 · 折合周额度 79%")).toBeTruthy();
    expect(drawer.getByText("每分钟可用周额度 0.01234%")).toBeTruthy();
    expect(drawer.getByText("Weekly 限制当前权重")).toBeTruthy();
    expect(drawer.queryByText("5h 限制当前权重")).toBeNull();
  });

  it("shows cached models and refreshes only the selected account in the drawer", async () => {
    // 目录查询异常时标注缓存，成功刷新后移除旧提示，被拒模型不能同时出现在可用列表。
    const account = oauthAccountsStatus.accounts[0];
    const cached = {
      status: "unknown" as const, refreshing: false, updatedAt: 1783814500, error: "模型目录读取失败",
      models: ["cached-sol"], rejected: []
    };
    oauthAccountsResponse = { ...oauthAccountsStatus, accounts: [{ ...account, modelCatalog: cached }] };
    oauthAccountsRefreshResponse = { ...oauthAccountsStatus, accounts: [{
      ...account, modelCatalog: {
        ...cached, status: "ready", error: null, models: ["current-sol", "rejected-sol"],
        rejected: [{ id: "rejected-sol", retryAt: 1783815000 }]
      }
    }] };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "账号 A" }));
    const section = within(await screen.findByRole("region", { name: "账号模型" }));
    expect(section.getByText("未知")).toBeTruthy();
    expect(section.getByText("模型目录读取失败")).toBeTruthy();
    expect(section.getByText("cached-sol")).toBeTruthy();
    expect(section.getByText(/上次成功更新/)).toBeTruthy();
    fireEvent.click(section.getByRole("button", { name: "刷新模型" }));
    expect(await section.findByText("current-sol")).toBeTruthy();
    expect(section.getByText("目录列出 2 个模型")).toBeTruthy();
    expect(section.getByText(/以实际请求结果为准/)).toBeTruthy();
    expect(section.queryByText("cached-sol")).toBeNull();
    expect(section.queryByRole("alert")).toBeNull();
    expect(section.getByText(/暂停至/)).toBeTruthy();
    expect(section.getAllByRole("listitem")).toHaveLength(1);
    expect(section.getByText("rejected-sol")).toBeTruthy();
    expect(capturedRequests.filter((r) => r.method === "POST").map((r) => r.url)).toEqual([
      "/admin/oauth/accounts/account-a/models/refresh"
    ]);
  });

  it("does not send a configured default absent from the account catalog", async () => {
    // 保留已配置的值供识别，不隐式换模型，也不能把它当成可用模型发送。
    modelCatalogResponse = { ...adminModelCatalog, source: "accounts", models: [adminModelCatalog.models[1]] };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "聊天" }));
    expect(await screen.findByText(/当前模型不可用/)).toBeTruthy();
    const option = screen.getByRole("option", { name: "gpt-5.5（当前不可用）" }) as HTMLOptionElement;
    expect(option.disabled).toBe(true);
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(option.parentElement!, { target: { value: "gpt-5.6-mini" } });
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it.each(["名称", "卡片空白区域"])("opens the selected OAuth account quota from its %s", async (entry) => {
    // 多账号下必须按账号键打开，不能把另一个账号的主额度或附加额度带入抽屉。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: [
        oauthAccountsStatus.accounts[0],
        {
          ...oauthAccountsStatus.accounts[0], key: "account-b", alias: "账号 B",
          usage: {
            ...codexUsageStatus,
            rateLimit: { ...codexUsageStatus.rateLimit, windows: [{ ...codexUsageStatus.rateLimit.windows[0], remainingPercent: 23 }] },
            additionalRateLimits: [{ ...codexUsageStatus.additionalRateLimits[0], limitName: "账号 B 附加额度" }]
          }
        }
      ]
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const trigger = await screen.findByRole("button", { name: "账号 B" });
    expect(trigger.tagName).toBe("BUTTON");
    expect(trigger.getAttribute("aria-haspopup")).toBe("dialog");
    expect(screen.queryByText("账号 B 附加额度")).toBeNull();
    fireEvent.click(entry === "名称" ? trigger : trigger.closest("article")!);
    const drawer = await screen.findByRole("dialog", { name: "额度详情" });
    expect(within(drawer).getByText("账号 B · Pro")).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Codex 主额度" })).toBeTruthy();
    expect(within(drawer).getByText("23%")).toBeTruthy();
    expect(within(drawer).getByText("账号 B 附加额度")).toBeTruthy();
    expect(within(drawer).queryByText("GPT-5.3-Codex-Spark")).toBeNull();
    expect(within(drawer).queryByText("67%")).toBeNull();
  });

  it.each([
    ["重命名", "重命名 OAuth 账号"],
    ["并发设置", "设置账号并发"],
    ["权重设置", "设置账号权重倍率"]
  ])("keeps %s independent from the quota drawer", async (action, title) => {
    // 编辑入口只打开对应设置，不能同时展开卡片详情遮住编辑弹窗。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: action }));
    expect(await screen.findByRole("dialog", { name: title })).toBeTruthy();
    expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull();
  });

  it("停用后丢弃迟到的旧额度快照，单独刷新不启用账号并可查看记录", async () => {
    // 模拟批量刷新先发出，直到停用操作成功后才返回旧的启用状态。
    const first = oauthAccountsStatus.accounts[0];
    const second = { ...first, alias: "账号 B", key: "account-b" };
    const initial = { ...oauthAccountsStatus, accounts: [first, second] };
    oauthAccountsResponse = initial;
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const card = within((await screen.findByRole("button", { name: "账号 A" })).closest("article")!);
    let finish!: (response: Response) => void;
    const delay = new Promise<Response>((resolve) => { finish = resolve; });
    vi.mocked(fetch).mockReturnValueOnce(delay);
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    oauthAccountsResponse = {
      ...initial, dispatchRevision: 5,
      accounts: [{ ...first, enabled: false, usage: null, lastSuccessfulRefreshAt: 0, usageRefreshFailures: 1 }, second]
    };
    fireEvent.click(card.getByRole("button", { name: "停用" }));
    expect(await card.findByText("刷新失败，自动重试中")).toBeTruthy();
    await act(async () => { finish(Response.json(initial)); });
    expect(card.getByText("已停用")).toBeTruthy();
    expect(card.queryByText("自动刷新已暂停")).toBeNull();
    oauthAccountsRefreshResponse = {
      ...oauthAccountsResponse, accounts: [{ ...first, enabled: false }, second]
    };
    fireEvent.click(card.getByRole("button", { name: "刷新额度" }));
    expect(await card.findByRole("progressbar")).toBeTruthy();
    expect(card.queryByText("刷新失败，自动重试中")).toBeNull();
    expect(card.getByRole("button", { name: "启用" })).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(capturedRequests).toContainEqual({ method: "POST", url: "/admin/oauth/accounts/account-a/refresh" });
    fireEvent.click(card.getByRole("button", { name: "账号 A" }));
    const history = await screen.findByRole("button", { name: "启停记录 展开" });
    expect(capturedRequests.some((item) => item.url.endsWith("/activation-history"))).toBe(false);
    fireEvent.click(history);
    expect(await screen.findByText("启用 → 停用")).toBeTruthy();
    expect(screen.getByText("单账户调度设置")).toBeTruthy();
    expect(screen.getByText("客户端 IP 本机（127.0.0.1）")).toBeTruthy();
  });

  it("停用账号通过轮询更新两种额度，保留停用状态", async () => {
    // 模拟后台首次查询结束，控制台只读取快照，无需用户手动刷新。
    const disabled = { ...oauthAccountsStatus.accounts[0], enabled: false, weight: 0, estimatedShare: 0 };
    oauthAccountsResponse = {
      ...oauthAccountsStatus, accounts: [{ ...disabled, usage: null, lastSuccessfulRefreshAt: 0 }]
    };
    const intervals = vi.spyOn(window, "setInterval");
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    expect(await screen.findByText("额度更新：尚未成功刷新")).toBeTruthy();
    const poll = intervals.mock.calls.find(([, delay]) => delay === 15000)?.[0];
    expect(typeof poll).toBe("function");
    oauthAccountsResponse = { ...oauthAccountsStatus, accounts: [disabled] };
    await act(async () => { if (typeof poll === "function") poll(); });
    expect(screen.getByText("已停用")).toBeTruthy();
    expect(screen.getByText(`额度更新：${new Date(1783814500 * 1000).toLocaleString()}`)).toBeTruthy();
    expect(capturedRequests.some(({ url }) => url.endsWith("/refresh"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "账号 A" }));
    const drawer = within(await screen.findByRole("dialog", { name: "额度详情" }));
    expect(drawer.getByText("67%")).toBeTruthy();
    expect(drawer.getByText("79%")).toBeTruthy();
    expect(drawer.queryByText(/自动刷新已暂停/)).toBeNull();
  });

  it("同名账号即使缺少额度快照也能按标识末六位区分", async () => {
    // 重启后首次额度查询完成前，账号页和调度弹窗仍需区分相同邮箱。
    const first = { ...oauthAccountsStatus.accounts[0], key: "key-123456", usage: null, enabled: false };
    oauthAccountsResponse = {
      ...oauthAccountsStatus, accounts: [first, { ...first, key: "key-654321", enabled: true }]
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const card = (await screen.findByRole("button", { name: "账号 A · …123456" })).closest("article")!;
    expect(within(card).getByText("已停用")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "配置" }));
    fireEvent.click(await screen.findByRole("button", { name: "设置账户调度策略" }));
    expect(screen.getByRole("checkbox", { name: /123456/ }).hasAttribute("checked")).toBe(false);
    expect(screen.getByRole("checkbox", { name: /654321/ }).hasAttribute("checked")).toBe(true);
  });

  it("调度保存冲突时重新读取账号并阻止再次提交旧草稿", async () => {
    // 其他页面停用后，同一份草稿不得用新的版本号再次提交。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    fireEvent.click(await screen.findByRole("button", { name: "设置账户调度策略" }));
    const save = await screen.findByRole("button", { name: "保存策略" });
    oauthAccountsResponse = { ...oauthAccountsStatus, dispatchRevision: 5 };
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ detail: "冲突" }, { status: 409 }));
    fireEvent.click(save);
    expect(await screen.findByText("账号启停状态或调度策略已变更，请重新打开设置。")).toBeTruthy();
    expect(save.hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    fireEvent.click(screen.getByRole("button", { name: "设置账户调度策略" }));
    fireEvent.click(screen.getByRole("button", { name: "保存策略" }));
    await waitFor(() => expect(capturedRequests).toContainEqual({
      url: "/admin/oauth/dispatch", method: "PUT", body: { mode: "multi", enabledAccountKeys: ["account-a"], dispatchRevision: 5 }
    }));
  });

  it("keeps enable, relogin and delete actions independent from the quota drawer", async () => {
    // 管理区内全部按钮都应隔离点击冒泡，并继续调用原本的操作。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: [oauthAccountsStatus.accounts[0], { ...oauthAccountsStatus.accounts[0], key: "account-b", alias: "账号 B" }]
    };
    oauthLoginStartResponse = { id: "login-actions", status: "waiting", message: "等待重新授权", output: [], accountKey: null };
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      render(<App />);
      fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
      const card = (await screen.findByRole("button", { name: "账号 A" })).closest("article")!;
      fireEvent.click(within(card).getByRole("button", { name: "停用" }));
      await waitFor(() => expect(capturedRequests).toContainEqual({
        url: "/admin/oauth/accounts/account-a", method: "PATCH", body: { enabled: false, dispatchRevision: 4 }
      }));
      expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull();
      fireEvent.click(within(card).getByRole("button", { name: "重新登录" }));
      expect(await screen.findByText("等待重新授权")).toBeTruthy();
      expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull();
      fireEvent.click(within(card).getByRole("button", { name: "删除" }));
      expect(confirm).toHaveBeenCalledWith("确认删除 账号 A（…ount-a）并清空该账号的请求和用量日志？此操作无法撤销。");
      expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull();
    } finally {
      confirm.mockRestore();
    }
  });

  it("opens an empty quota drawer when an OAuth account has no usage data", async () => {
    // 未成功读取额度的账号仍可点击，并提供明确反馈而不是静默无响应。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({ ...account, usage: null }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "账号 A" }));
    const drawer = await screen.findByRole("dialog", { name: "额度详情" });
    expect(within(drawer).getByText("暂无额度数据")).toBeTruthy();
    expect(within(drawer).queryByRole("heading", { name: "Codex 主额度" })).toBeNull();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "额度详情" })).toBeNull();
  });

  it("updates an open OAuth quota drawer when an in-flight refresh completes", async () => {
    // 刷新尚未完成时打开详情，返回的新快照必须同时更新卡片与抽屉。
    oauthAccountsRefreshResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        usage: {
          ...codexUsageStatus,
          rateLimit: { ...codexUsageStatus.rateLimit, windows: [{ ...codexUsageStatus.rateLimit.windows[0], remainingPercent: 42 }] }
        }
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const trigger = await screen.findByRole("button", { name: "账号 A" });
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    fireEvent.click(trigger);
    const drawer = await screen.findByRole("dialog", { name: "额度详情" });
    await waitFor(() => expect(within(drawer).getByText("42%")).toBeTruthy());
    expect(screen.getByRole("progressbar", { name: "账号 A 5h 剩余额度" }).getAttribute("aria-valuenow")).toBe("42");
  });

  it("refreshes the visible multi-account quota snapshot", async () => {
    // 刷新按钮应替换账号卡片使用的 oauthAccounts，而不是只更新隐藏的单账号兼容数据。
    oauthAccountsRefreshResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        usage: {
          ...codexUsageStatus,
          rateLimit: {
            ...codexUsageStatus.rateLimit,
            windows: codexUsageStatus.rateLimit.windows.map((window, index) =>
              index === 0 ? { ...window, usedPercent: 58, remainingPercent: 42 } : window
            )
          }
        }
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "额度状态" }));
    expect(await screen.findByText("67%")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "刷新" }));

    expect(await screen.findByText("42%")).toBeTruthy();
    expect(
      capturedRequests.some(
        (request) => request.url === "/admin/oauth/accounts/refresh" && request.method === "POST"
      )
    ).toBe(true);
  });

  it("shows an account error when a quota refresh partially fails", async () => {
    // 后端按部分成功返回快照时，失败账号应保留旧额度并明确展示错误。
    oauthAccountsRefreshResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        lastError: "额度读取失败"
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "额度状态" }));
    await screen.findByText("67%");

    fireEvent.click(screen.getByRole("button", { name: "刷新" }));

    expect(await screen.findByText("额度读取失败")).toBeTruthy();
    expect(await screen.findByText("67%")).toBeTruthy();
  });

  it.each(["OAuth 账号", "额度状态"])("%s 对暂时失败标黄，连续失败标红，成功后移除提示", async (page) => {
    // 保留上次余量，重试期间只展示一条明确提示，不重复显示红色错误和刷新中。
    const snapshot = (failures: number, stale: boolean): OAuthAccountsSnapshot => ({
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account, usageRefreshFailures: failures, usageStale: stale, usageRefreshing: failures === 1,
        lastError: "额度读取超时"
      }))
    });
    oauthAccountsResponse = snapshot(1, false);
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: page }));
    const retry = await screen.findByText("刷新失败，自动重试中");
    expect(retry.classList.contains("quota-retry")).toBe(true);
    expect(screen.getByText("连续失败 1 次")).toBeTruthy();
    expect(screen.getByText("额度读取超时").classList.contains("quota-retry")).toBe(true);
    expect(screen.queryByText("数据已过期")).toBeNull();
    expect(screen.queryByText("刷新中…")).toBeNull();
    expect(screen.getAllByText("67%").length).toBeGreaterThan(0);

    oauthAccountsRefreshResponse = snapshot(3, true);
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    expect(await screen.findByText("数据已过期")).toBeTruthy();
    expect(screen.getByText("连续失败 3 次")).toBeTruthy();
    expect(screen.getByText("额度读取超时").classList.contains("quota-error")).toBe(true);
    expect(screen.queryByText("刷新失败，自动重试中")).toBeNull();

    oauthAccountsRefreshResponse = oauthAccountsStatus;
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() => expect(screen.queryByText("数据已过期")).toBeNull());
    expect(screen.queryByText("额度读取超时")).toBeNull();
    expect(screen.queryByText(/连续失败/)).toBeNull();
  });

  it.each(["OAuth 账号", "额度状态"])("%s 无快照时区分首次读取、临时失败和登录失效", async (page) => {
    // 尚未成功读取的账号也要能看到原因，不能被筛掉或显示其他账号的缓存。
    const base = { ...oauthAccountsStatus.accounts[0], lastSuccessfulRefreshAt: 0, usage: null };
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: [
        { ...base, status: "login_required", usageStale: true, lastError: "OAuth 凭据缺失或失效" },
        { ...base, key: "b", alias: "账号 B", usageRefreshFailures: 2, lastError: "上游额度查询受限" },
        { ...base, key: "c", alias: "账号 C", usageRefreshing: true }
      ]
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: page }));
    expect((await screen.findByText("需要重新登录")).classList.contains("login-required")).toBe(true);
    expect(screen.getByText("OAuth 凭据缺失或失效")).toBeTruthy();
    expect(screen.getByText("刷新失败，自动重试中")).toBeTruthy();
    expect(screen.getByText("上游额度查询受限")).toBeTruthy();
    expect(screen.getByText("刷新中…")).toBeTruthy();
    expect(screen.getAllByText(/尚未成功刷新/)).toHaveLength(3);
    expect(screen.queryByText("数据已过期")).toBeNull();
    expect(capturedRequests.some((request) => request.url === "/admin/codex/usage")).toBe(false);
  });

  it("shows scaled decimal weight and the five-hour reset time", async () => {
    // 账号卡片应该使用易读权重，并直接展示主额度重置时间。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));

    expect(await screen.findByText("3.38")).toBeTruthy();
    expect(screen.queryByText("3.38e-3")).toBeNull();
    expect(await screen.findByText("5h 重置")).toBeTruthy();
    expect(await screen.findByText(new Date(1783814968 * 1000).toLocaleString())).toBeTruthy();
  });

  it.each([
    { weekly: 0, fiveHour: 100, expected: "Weekly" },
    { weekly: 0, fiveHour: 0, expected: "Weekly" },
    { weekly: 79, fiveHour: 0, expected: "5h" },
    { weekly: 0.1, fiveHour: 67, expected: "5h" }
  ])("shows $expected when weekly remaining is $weekly and five-hour remaining is $fiveHour", async ({ weekly, fiveHour, expected }) => {
    // 周额度耗尽优先，剩余、重置时间和进度条必须同时切到对应真实窗口。
    const windows = codexUsageStatus.rateLimit.windows.map((window) => ({
      ...window,
      remainingPercent: window.label === "Weekly" ? weekly : fiveHour
    })).reverse();
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account, usage: { ...codexUsageStatus, rateLimit: { ...codexUsageStatus.rateLimit, windows } }
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const card = (await screen.findByRole("button", { name: "账号 A" })).closest("article")!;
    const selected = windows.find((window) => window.label === expected)!;
    const other = windows.find((window) => window.label !== expected)!;
    const metrics = card.querySelector(".oauth-account-metrics")!;
    const remaining = within(metrics as HTMLElement).getByText(`${expected} 剩余`).parentElement!;
    expect(within(remaining).getByText(`${selected.remainingPercent}%`)).toBeTruthy();
    expect(within(card).getByText(`${expected} 重置`)).toBeTruthy();
    expect(within(card).getByText(new Date(selected.resetAt * 1000).toLocaleString())).toBeTruthy();
    expect(within(card).queryByText(new Date(other.resetAt * 1000).toLocaleString())).toBeNull();
    const progress = within(card).getByRole("progressbar", { name: `账号 A ${expected} 剩余额度` });
    expect(progress.getAttribute("aria-valuenow")).toBe(String(selected.remainingPercent));
    expect((progress.firstElementChild as HTMLElement).style.width).toBe(`${selected.remainingPercent}%`);
    fireEvent.click(within(card).getByRole("button", { name: "账号 A" }));
    const drawer = await screen.findByRole("dialog", { name: "额度详情" });
    const mainQuota = within(drawer).getByRole("heading", { name: "Codex 主额度" }).closest("section")!;
    expect(within(mainQuota).getByText("5h 剩余")).toBeTruthy();
    expect(within(mainQuota).getByText("Weekly 剩余")).toBeTruthy();
  });

  it.each([
    { label: "5h", remaining: 0 },
    { label: "Weekly", remaining: 0 },
    { label: "Weekly", remaining: 25 }
  ])("keeps the only real $label quota window with $remaining remaining", async ({ label, remaining }) => {
    // 单窗口账号沿用实际窗口，不能虚构 5h 或 Weekly 数值及重置时间。
    const window = { ...codexUsageStatus.rateLimit.windows.find((item) => item.label === label)!, remainingPercent: remaining };
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account, usage: { ...codexUsageStatus, rateLimit: { ...codexUsageStatus.rateLimit, windows: [window] } }
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const progress = await screen.findByRole("progressbar", { name: `账号 A ${label} 剩余额度` });
    expect(progress.getAttribute("aria-valuenow")).toBe(String(remaining));
    expect(screen.getByText(`${label} 重置`)).toBeTruthy();
    expect(screen.getByText(new Date(window.resetAt * 1000).toLocaleString())).toBeTruthy();
    expect(screen.queryByText(`${label === "5h" ? "Weekly" : "5h"} 重置`)).toBeNull();
  });

  it.each([
    { before: 79, after: 0, expected: "Weekly" },
    { before: 0, after: 79, expected: "5h" }
  ])("switches the quota summary to $expected after a weekly refresh from $before to $after", async ({ before, after, expected }) => {
    // 刷新后双向切换窗口，避免标签、时间或进度条残留上一次的选择。
    const snapshot = (remaining: number) => ({
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        usage: {
          ...codexUsageStatus,
          rateLimit: {
            ...codexUsageStatus.rateLimit,
            windows: codexUsageStatus.rateLimit.windows.map((window) =>
              window.label === "Weekly" ? { ...window, remainingPercent: remaining } : window
            )
          }
        }
      }))
    });
    oauthAccountsResponse = snapshot(before);
    oauthAccountsRefreshResponse = snapshot(after);
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const initial = before === 0 ? "Weekly" : "5h";
    await screen.findByRole("progressbar", { name: `账号 A ${initial} 剩余额度` });
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    const progress = await screen.findByRole("progressbar", { name: `账号 A ${expected} 剩余额度` });
    expect(progress.getAttribute("aria-valuenow")).toBe(String(expected === "Weekly" ? 0 : 67));
    expect(screen.queryByRole("progressbar", { name: `账号 A ${initial} 剩余额度` })).toBeNull();
    expect(screen.getByText(`${expected} 重置`)).toBeTruthy();
    const selected = codexUsageStatus.rateLimit.windows.find((window) => window.label === expected)!;
    expect(screen.getByText(new Date(selected.resetAt * 1000).toLocaleString())).toBeTruthy();
  });

  it("forces quota refresh from the OAuth account page and replaces stale data", async () => {
    // 账号页按钮必须查询上游，并用成功返回的时间和额度替换旧缓存。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({ ...account, usageStale: true }))
    };
    oauthAccountsRefreshResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        lastSuccessfulRefreshAt: 1783814600,
        usage: {
          ...codexUsageStatus,
          rateLimit: {
            ...codexUsageStatus.rateLimit,
            windows: [{ ...codexUsageStatus.rateLimit.windows[0], remainingPercent: 98, usedPercent: 2 }]
          }
        }
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    expect(await screen.findByText("数据已过期")).toBeTruthy();
    expect(screen.getByText(`额度更新：${new Date(1783814500 * 1000).toLocaleString()}`)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() => expect(screen.queryByText("数据已过期")).toBeNull());
    expect(screen.getByText(`额度更新：${new Date(1783814600 * 1000).toLocaleString()}`)).toBeTruthy();
    expect(screen.getByRole("progressbar", { name: "账号 A 5h 剩余额度" }).getAttribute("aria-valuenow")).toBe("98");
    expect(capturedRequests.some((request) => request.url === "/admin/oauth/accounts/refresh" && request.method === "POST")).toBe(true);
  });

  it("separates current concurrency from the unlimited limit", async () => {
    // OAuth 账号页只保留配置上限，实时占用迁移到独立负载页。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));

    expect(await screen.findByText("并发上限")).toBeTruthy();
    expect(await screen.findByText("不限制")).toBeTruthy();
    expect(screen.queryByText("当前并发")).toBeNull();
  });

  it("configures a single-account dispatch policy in a themed dialog", async () => {
    // 配置页通过独立弹窗保存调度模式，不混入普通 YAML 保存按钮。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    fireEvent.click(await screen.findByRole("button", { name: "设置账户调度策略" }));

    expect(await screen.findByRole("dialog", { name: "设置账户调度策略" })).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "单账户模式" }));
    fireEvent.change(screen.getByRole("combobox", { name: "单账户选择" }), { target: { value: "account-a" } });
    fireEvent.click(screen.getByRole("button", { name: "保存策略" }));

    await waitFor(() => {
      expect(capturedRequests).toContainEqual({
        url: "/admin/oauth/dispatch",
        method: "PUT",
        body: { mode: "single", singleAccountKey: "account-a", dispatchRevision: 4 }
      });
    });
  });

  it("shows account concurrency load below OAuth accounts and refreshes every second", async () => {
    // 负载页独立展示当前并发和等待队列，并只在页面可见时持续刷新。
    render(<App />);
    const navButtons = await screen.findAllByRole("button");
    const oauthIndex = navButtons.findIndex((button) => button.textContent === "OAuth 账号");
    const loadIndex = navButtons.findIndex((button) => button.textContent === "账户并发负载");
    expect(loadIndex).toBe(oauthIndex + 1);

    fireEvent.click(screen.getByRole("button", { name: "账户并发负载" }));
    expect(await screen.findByRole("heading", { name: "账户并发负载" })).toBeTruthy();
    expect(await screen.findByText("等待队列")).toBeTruthy();
    expect(await screen.findByText("3", { selector: "strong" })).toBeTruthy();
    expect(await screen.findByText("账号 A")).toBeTruthy();
    expect(await screen.findByText("2 / 不限制")).toBeTruthy();
    expect(await screen.findByText("5h 剩余额度：67%")).toBeTruthy();
    expect(await screen.findByText(`重置：${new Date(1783814968 * 1000).toLocaleString()}`)).toBeTruthy();

    const initialLoads = capturedRequests.filter((request) => request.url === "/admin/oauth/accounts").length;
    await new Promise((resolve) => window.setTimeout(resolve, 1100));
    await waitFor(() => {
      expect(capturedRequests.filter((request) => request.url === "/admin/oauth/accounts").length).toBeGreaterThan(initialLoads);
    });
  });

  it("shows an accessible five-hour quota bar on OAuth account cards", async () => {
    // OAuth 账号卡片用进度条直观展示主额度剩余比例。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));

    const progress = await screen.findByRole("progressbar", { name: "账号 A 5h 剩余额度" });
    expect(progress.getAttribute("aria-valuenow")).toBe("67");
    expect((progress.firstElementChild as HTMLElement).style.width).toBe("67%");
    const footer = progress.closest(".oauth-account-footer");
    expect(footer).toBeTruthy();
    expect(footer?.querySelector(".oauth-account-actions")).toBeTruthy();
  });

  it("shows separate Web and CLI authorization states without duplicating the account", async () => {
    // 授权只作为同一账号的两份凭据展示，当前来源、失效状态和更新时间均可辨认。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        source: "web-oauth",
        authorizations: [
          { source: "web-oauth", status: "available", active: true, updatedAt: 1783814600 },
          { source: "codex-cli", status: "login_required", active: false, updatedAt: 1783814500 }
        ]
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const statuses = await screen.findByLabelText("账号 A 授权状态");
    expect(statuses.textContent).toContain("Web已保存 · 当前使用");
    expect(statuses.textContent).toContain("CLI需要重新登录");
    expect(statuses.textContent).toContain(new Date(1783814600 * 1000).toLocaleString());
    expect(screen.getAllByRole("heading", { name: "账号 A" })).toHaveLength(1);
    expect(screen.getByText(/当前授权 Web/)).toBeTruthy();
  });

  it("shows a missing authorization slot without suggesting it is currently in use", async () => {
    // 没有另一种授权时显示未授权，不把缺失凭据伪装成可用备份。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({
        ...account,
        authorizations: [
          { source: "web-oauth", status: "missing", active: false, updatedAt: 0 },
          { source: "codex-cli", status: "login_required", active: false, updatedAt: 1783814500 }
        ]
      }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const statuses = await screen.findByLabelText("账号 A 授权状态");
    expect(statuses.textContent).toContain("Web未授权");
    expect(statuses.textContent).not.toContain("当前使用");
    expect(screen.getByText(/无可用授权/)).toBeTruthy();
  });

  it("scales each capacity track by account limit or observed unlimited load", async () => {
    // 统一刻度为 5：不限账户当前 5 占满，上限 2 的账户轨道只占 40%。
    const baseAccount = oauthAccountsStatus.accounts[0];
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      globalCurrentConcurrency: 5,
      accounts: [
        { ...baseAccount, alias: "不限账户", currentConcurrency: 5, maxConcurrency: null },
        { ...baseAccount, key: "account-b", alias: "有限账户", currentConcurrency: 0, maxConcurrency: 2 }
      ]
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "账户并发负载" }));

    const unlimitedCapacity = await screen.findByLabelText("不限账户 并发容量");
    const unlimitedActive = await screen.findByLabelText("不限账户 当前并发");
    const limitedCapacity = await screen.findByLabelText("有限账户 并发容量");
    const limitedActive = await screen.findByLabelText("有限账户 当前并发");

    expect(unlimitedCapacity.style.width).toBe("100%");
    expect(unlimitedActive.style.width).toBe("100%");
    expect(limitedCapacity.style.width).toBe("40%");
    expect(limitedActive.style.width).toBe("0%");
  });

  it("removes the legacy auth path field from config", async () => {
    // 旧单账号认证路径已停止兼容，配置页不应继续展示该输入框。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));

    expect(screen.queryByText("旧单账号 Auth path（仅兼容迁移）")).toBeNull();
  });

  it("hides raw login output after success and dismisses the notice", async () => {
    // 成功提示只短暂说明结果，不能继续铺开 CLI 原始日志。
    oauthLoginStartResponse = {
      id: "login-success",
      deviceAuth: false,
      status: "success",
      message: "OAuth 账号添加成功",
      output: ["Successfully logged in", "https://auth.openai.com/private"],
      accountKey: "account-a"
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "添加账号" }));

    expect(await screen.findByText("OAuth 账号添加成功")).toBeTruthy();
    expect(screen.queryByText("Successfully logged in")).toBeNull();
    await waitFor(() => expect(screen.queryByText("OAuth 账号添加成功")).toBeNull(), { timeout: 4000 });
  });

  it("restores an active OAuth login and lets the user cancel it", async () => {
    // 页面刷新后应从后端恢复登录状态，取消时终止同一个会话。
    oauthActiveLoginResponse = {
      id: "login-active",
      deviceAuth: false,
      status: "waiting",
      message: "等待浏览器完成登录",
      output: ["请在浏览器中完成授权"],
      accountKey: null
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));

    expect(await screen.findByText("等待浏览器完成登录")).toBeTruthy();
    expect(await screen.findByText("请在浏览器中完成授权")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "取消登录" }));

    expect(await screen.findByText("登录已取消")).toBeTruthy();
    expect(capturedRequests).toContainEqual({
      url: "/admin/oauth/login/login-active",
      method: "DELETE"
    });
  });

  it("reuses the same waiting session when relogin is clicked again", async () => {
    // 账号卡片重复点击重新登录时仍向后端请求接管，不产生第二个前端轮询器。
    oauthLoginStartResponse = {
      id: "login-reused",
      deviceAuth: false,
      status: "waiting",
      message: "等待浏览器完成登录",
      output: [],
      accountKey: null
    };
    oauthActiveLoginResponse = oauthLoginStartResponse;
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    const relogin = await screen.findByRole("button", { name: "重新登录" });

    fireEvent.click(relogin);
    fireEvent.click(relogin);

    await waitFor(() => {
      expect(
        capturedRequests.filter(
          (request) => request.url === "/admin/oauth/login" && request.method === "POST"
        )
      ).toHaveLength(2);
    });
    expect(await screen.findByText("等待浏览器完成登录")).toBeTruthy();
  });

  it("edits account alias in a themed dialog", async () => {
    // 重命名应使用页面内对话框，并提交新的账号别名。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "重命名" }));

    const dialog = await screen.findByRole("dialog", { name: "重命名 OAuth 账号" });
    const input = screen.getByRole("textbox", { name: "账号别名" });
    fireEvent.change(input, { target: { value: "主力账号" } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));

    expect(dialog).toBeTruthy();
    await waitFor(() => {
      expect(capturedRequests).toContainEqual({
        url: "/admin/oauth/accounts/account-a",
        method: "PATCH",
        body: { alias: "主力账号" }
      });
    });
  });

  it("sets account concurrency with an explicit unlimited choice", async () => {
    // 并发设置弹窗应该用明确模式代替留空约定。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "并发设置" }));

    expect(await screen.findByRole("dialog", { name: "设置账号并发" })).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "限制并发" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "最大并发数" }), { target: { value: "8" } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      expect(capturedRequests).toContainEqual({
        url: "/admin/oauth/accounts/account-a",
        method: "PATCH",
        body: { maxConcurrency: 8 }
      });
    });
  });

  it.each([0.3, 1.25, 7.5])("saves a custom account multiplier of %s and displays the returned value", async (multiplier) => {
    // 不在快捷项中的小数也能保存，并使用后端返回的有效倍率更新卡片。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    expect(await screen.findByText("1×", { selector: "strong" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "权重设置" }));
    expect(await screen.findByRole("dialog", { name: "设置账号权重倍率" })).toBeTruthy();
    const input = screen.getByRole("spinbutton", { name: "自定义倍率" }) as HTMLInputElement;
    expect(input.step).toBe("any");
    expect(input.value).toBe("1");
    fireEvent.change(input, { target: { value: String(multiplier) } });
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({ ...account, weightMultiplier: multiplier }))
    };
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(capturedRequests).toContainEqual({
      url: "/admin/oauth/accounts/account-a", method: "PATCH", body: { weightMultiplier: multiplier }
    }));
    expect(await screen.findByText(`${multiplier}×`, { selector: "strong" })).toBeTruthy();
    expect(screen.queryByRole("dialog", { name: "设置账号权重倍率" })).toBeNull();
  });

  it("loads the persisted custom multiplier and can restore the default", async () => {
    // 重新打开弹窗时展示已保存值，恢复默认始终发送数值 1。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({ ...account, weightMultiplier: 7.5 }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "权重设置" }));
    const input = await screen.findByRole("spinbutton", { name: "自定义倍率" }) as HTMLInputElement;
    expect(input.value).toBe("7.5");
    fireEvent.click(screen.getByRole("button", { name: "恢复默认（1×）" }));
    expect(input.value).toBe("1");
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(capturedRequests).toContainEqual({
      url: "/admin/oauth/accounts/account-a", method: "PATCH", body: { weightMultiplier: 1 }
    }));
  });

  it("allows a shortcut without submitting until save is clicked", async () => {
    // 快捷选择只是填写输入框，仍允许之后改成其他自定义值。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "权重设置" }));
    fireEvent.click(await screen.findByRole("button", { name: "2×" }));
    expect((screen.getByRole("spinbutton", { name: "自定义倍率" }) as HTMLInputElement).value).toBe("2");
    expect(capturedRequests.some((request) => request.method === "PATCH")).toBe(false);
    fireEvent.change(screen.getByRole("spinbutton", { name: "自定义倍率" }), { target: { value: "2.75" } });
    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(capturedRequests).toContainEqual({
      url: "/admin/oauth/accounts/account-a", method: "PATCH", body: { weightMultiplier: 2.75 }
    }));
  });

  it.each(["", "0", "-1", "0.0000001", "1000001"])("rejects an invalid custom multiplier of '%s'", async (value) => {
    // 即使绕过原生表单约束，组件校验也不能把非法倍率提交给后端。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    fireEvent.click(await screen.findByRole("button", { name: "权重设置" }));
    fireEvent.change(await screen.findByRole("spinbutton", { name: "自定义倍率" }), { target: { value } });
    fireEvent.submit(screen.getByRole("dialog", { name: "设置账号权重倍率" }));
    expect(await screen.findByText("权重倍率必须是 0.000001 至 1000000 之间的数字")).toBeTruthy();
    expect(capturedRequests.some((request) => request.method === "PATCH")).toBe(false);
  });

  it("keeps a very small nonzero dispatch weight visible", async () => {
    // 极小倍率下仍显示非零有效权重，避免误以为账号已经被停用。
    oauthAccountsResponse = {
      ...oauthAccountsStatus,
      accounts: oauthAccountsStatus.accounts.map((account) => ({ ...account, weight: 1e-10, weightMultiplier: 0.000001 }))
    };
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "OAuth 账号" }));
    expect(await screen.findByText("1.00e-7")).toBeTruthy();
    expect(screen.getByText("0.000001×", { selector: "strong" })).toBeTruthy();
  });

  it("keeps only default model on the ordinary config page", async () => {
    // 服务配置页不再展示全局 effort 和快速模式。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));

    expect(await screen.findByLabelText("默认模型")).toBeTruthy();
    expect(screen.queryByText("Reasoning effort")).toBeNull();
    expect(screen.queryByText("默认快速模式")).toBeNull();
  });

  it("refreshes and saves with the model catalog lifecycle", async () => {
    // 手动刷新应强刷 CLI；保存后只重新读取非强制目录，避免无意义地连点 CLI。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));
    fireEvent.click(await screen.findByRole("button", { name: "刷新" }));

    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/models?refresh=true")).toBe(true);
    });

    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/config" && request.method === "PATCH")).toBe(
        true
      );
    });
    const patchIndex = capturedRequests.findIndex(
      (request) => request.url === "/admin/config" && request.method === "PATCH"
    );
    const afterPatch = capturedRequests.slice(patchIndex + 1).map((request) => request.url);
    expect(afterPatch).toContain("/admin/models");
    expect(afterPatch).not.toContain("/admin/models?refresh=true");
  });

  it("falls back to config models when the model catalog cannot be loaded", async () => {
    // 目录接口失败时仍应保留配置里的模型，避免配置页无法保存当前值。
    modelEndpointAvailable = false;
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "配置" }));

    expect(await screen.findByText("模型目录读取失败：catalog unavailable")).toBeTruthy();
    const modelSelect = (await screen.findByLabelText("默认模型")) as HTMLSelectElement;
    expect([...modelSelect.options].map((option) => option.value)).toEqual(["gpt-5.5"]);
  });

  it("filters request logs and opens a safe metadata drawer", async () => {
    // 日志页应支持按文本过滤，点击后通过右侧抽屉展示安全元数据。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/requests?limit=1000")).toBe(true);
    });
    fireEvent.change(await screen.findByPlaceholderText("搜索日志"), { target: { value: "/v1/responses" } });

    expect(await screen.findByText("/v1/responses")).toBeTruthy();
    expect(screen.queryByText("/v1/chat/completions")).toBeNull();

    fireEvent.click(screen.getByText("/v1/responses"));
    const dialog = await screen.findByRole("dialog", { name: "请求详情" });
    expect(dialog).toBeTruthy();
    expect(await screen.findByText("Request ID")).toBeTruthy();
    expect(await screen.findByText("resp_1")).toBeTruthy();
    expect(await screen.findByText("非流式")).toBeTruthy();
    expect(await screen.findByText("medium")).toBeTruthy();
    expect(await screen.findByText("关闭")).toBeTruthy();
    expect(await screen.findByText("标准")).toBeTruthy();
    expect(within(dialog).getByText("owner@example.com")).toBeTruthy();
    expect(within(dialog).queryByText("账号额度")).toBeNull();
    expect(within(dialog).queryByText("绑定诊断")).toBeNull();
    expect(await screen.findByText("本机（127.0.0.1）")).toBeTruthy();
    expect(screen.queryByText("request id")).toBeNull();

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "请求详情" })).toBeNull());
  });

  it("日志标记成功换号，支持搜索并在详情中区分同名账号和耗尽窗口", async () => {
    // 固定同名账号，确保换号方向可以用键尾辨认。
    requestLogsResponse = [requestLogItems[0], {
      ...requestLogItems[1], switched_from: "account-b", switch_reason: "Weekly"
    }];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    const reason = "owner@example.com …ount-b → owner@example.com …ount-a · Weekly 额度耗尽";
    expect(await screen.findByTitle(reason)).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText("搜索日志"), { target: { value: "换号" } });
    expect(screen.queryByText("/v1/chat/completions")).toBeNull();
    fireEvent.click(screen.getByText("换号"));
    const drawer = within(await screen.findByRole("dialog", { name: "请求详情" }));
    expect(drawer.getByText("自动换号")).toBeTruthy();
    expect(drawer.getByText(reason)).toBeTruthy();
  });

  it("仅成功重建显示标记，查无记录要明确说明证据不足", async () => {
    // 和早期无诊断的日志一起搜索时，只显示有重建证据的请求。
    requestLogsResponse = [requestLogItems[0], {
      ...requestLogItems[1],
      binding: {
        previous: "none", input_keys: 2, matched: 0, expired: 0, failed_keys: 0, lookup: "missing", blocked: null,
        output_reasoning: true, output_keys: 2, has_response_id: true, write: "saved", rebuilt: true
      }
    }];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    expect(await screen.findByTitle("绑定缺失，自动重建")).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText("搜索日志"), { target: { value: "自动重建" } });
    expect(screen.queryByText("/v1/chat/completions")).toBeNull();
    fireEvent.click(screen.getByText("重建"));
    const drawer = within(await screen.findByRole("dialog", { name: "请求详情" }));
    expect(drawer.getByText("绑定诊断")).toBeTruthy();
    expect(drawer.getByText("命中 0/2 · 已过期 0 · 无记录 2")).toBeTruthy();
    expect(drawer.getByText(/证据不足/)).toBeTruthy();
    expect(drawer.getByText("有 · 2 个索引")).toBeTruthy();
    expect(drawer.getByText("已写入")).toBeTruthy();
  });

  it("绑定过期但工具历史不完整时显示拦截原因，未完成输出保留未知状态", async () => {
    // 在选账号前返回的错误也要显示输入证据。
    requestLogsResponse = [{
      ...requestLogItems[1], status_code: 409, account_key: null, account_alias: null,
      binding: {
        previous: "expired", input_keys: 1, matched: 0, expired: 1, failed_keys: 0, lookup: "missing", blocked: "tools",
        output_reasoning: null, output_keys: 0, has_response_id: null, write: "not_completed", rebuilt: false
      }
    }];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    fireEvent.change(await screen.findByPlaceholderText("搜索日志"), { target: { value: "过期" } });
    fireEvent.click(await screen.findByText("/v1/responses"));
    const drawer = within(await screen.findByRole("dialog", { name: "请求详情" }));
    expect(drawer.getByText("已过期")).toBeTruthy();
    expect(drawer.getByText("工具调用与结果未完整配对")).toBeTruthy();
    expect(drawer.getByText("响应未完成，未写入")).toBeTruthy();
    expect(drawer.queryByText(/证据不足/)).toBeNull();
    expect(screen.queryByText("重建")).toBeNull();
  });

  it("搜索写入失败能找到此前失败标识的回放，不与本轮写入混淆", async () => {
    // 输入关联的写入失败来自上一轮，本轮重建可能已经成功。
    requestLogsResponse = [requestLogItems[0], {
      ...requestLogItems[1],
      binding: {
        previous: "write_failed", input_keys: 1, matched: 0, expired: 0, failed_keys: 1, lookup: "missing",
        blocked: null, output_reasoning: false, output_keys: 0, has_response_id: true, write: "saved", rebuilt: true
      }
    }];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    fireEvent.change(await screen.findByPlaceholderText("搜索日志"), { target: { value: "写入失败" } });
    fireEvent.click(await screen.findByText("重建"));
    const drawer = within(await screen.findByRole("dialog", { name: "请求详情" }));
    expect(drawer.getByText("曾写入失败")).toBeTruthy();
    expect(drawer.getByText(/曾写入失败 1/)).toBeTruthy();
    expect(drawer.getByText("已写入")).toBeTruthy();
    expect(drawer.queryByText(/证据不足/)).toBeNull();
    expect(screen.queryByText("/v1/chat/completions")).toBeNull();
    expect(await drawer.findByText("2026-12-30 10:02:03")).toBeTruthy();
    expect(drawer.getByText("SQLite 数据库锁定")).toBeTruthy();
    expect(drawer.getByText("owner@example.com · …ount-b")).toBeTruthy();
    fireEvent.click(drawer.getByRole("button", { name: "查看原请求日志" }));
    expect(drawer.getByText("resp_source")).toBeTruthy();
    expect(drawer.getByText("绑定写入失败 · SQLite 数据库锁定")).toBeTruthy();
    expect(drawer.getByText("失败证据已保存，保留 15 天")).toBeTruthy();
    fireEvent.click(drawer.getByRole("button", { name: "返回上一条" }));
    expect(drawer.getByText("resp_1")).toBeTruthy();
    expect(await drawer.findByText("查看原请求日志")).toBeTruthy();
  });

  it("关联已清理时保留请求当时的诊断，隐藏原请求入口", async () => {
    // 历史诊断能确认当时匹配过的事实，15 天后不能再打开来源。
    requestLogsResponse = [{
      ...requestLogItems[1], id: "req_expired_link",
      binding: {
        previous: "write_failed", input_keys: 0, matched: 0, expired: 0, failed_keys: 0, lookup: "missing",
        blocked: "messages", output_reasoning: null, output_keys: 0, has_response_id: null,
        write: "not_completed", rebuilt: false
      }
    }];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    fireEvent.click(await screen.findByText("/v1/responses"));
    const drawer = within(await screen.findByRole("dialog", { name: "请求详情" }));
    expect(await drawer.findByText(/关联证据已清理或不可用/)).toBeTruthy();
    expect(drawer.getByText("曾写入失败")).toBeTruthy();
    expect(drawer.queryByText("查看原请求日志")).toBeNull();
  });

  it("分开展示额度余量、观测变化和估算，缺少 5h 时保留周额度的位置", async () => {
    // 故意将周窗口排在前面，保证两列始终按时长识别。
    const at = new Date(2026, 11, 21, 11, 30, 12).getTime() / 1000;
    const week = { minutes: 10080 as const, remaining_percent: 85, reset_at: at + 3600,
      change_pp: 0, estimate_pp: null, samples: 0 };
    requestLogsResponse = [
      { ...requestLogItems[0], quota: { observed_at: at, previous_at: null, windows: [week] } },
      { ...requestLogItems[1], quota: { observed_at: at, previous_at: at - 60, windows: [
        week, { minutes: 300, remaining_percent: 0, reset_at: at + 1800,
          change_pp: 2, estimate_pp: 0.00001, samples: 6 }
      ] } }
    ];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    expect(await screen.findByText("— / 85%")).toBeTruthy();
    expect(screen.getByText("<0.001% / —")).toBeTruthy();
    fireEvent.click(screen.getByText("0% / 85%"));
    const drawer = within(await screen.findByRole("dialog", { name: "请求详情" }));
    expect(drawer.getByText("2026-12-21 11:30:12")).toBeTruthy();
    expect(drawer.getByText("2026-12-21 11:29:12")).toBeTruthy();
    expect(drawer.getByText("2026-12-21 12:30:12")).toBeTruthy();
    expect(drawer.getByText("未观察到变化")).toBeTruthy();
    expect(drawer.getByText("下降 2 个百分点")).toBeTruthy();
    expect(drawer.getByText("约 <0.001%（6 条样本）")).toBeTruthy();
  });

  it("无快照的旧行可在增量刷新后显示估算，详情区分两个窗口的系数来源", async () => {
    const owner = requestLogItems[1];
    requestLogsResponse = [owner];
    render(<App />);
    await screen.findByRole("button", { name: "请求日志" });
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "请求日志" })));
    const table = within(screen.getByRole("table"));
    fireEvent.click(table.getByText(owner.path));
    const detail = within(screen.getByRole("dialog", { name: "请求详情" }));
    expect(detail.queryByText("账号额度")).toBeNull();
    // 只传新增日志，旧行对应的估值随本轮样本一起更新。
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({
      items: [{ ...owner, id: "new" }], delta: true, cursor: "next",
      estimates: { [owner.id]: {
        300: { estimate_pp: 4.74758, samples: 257, historical: true },
        10080: { estimate_pp: 0.74076, samples: 257, historical: false }
      } }
    }));
    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(table.getByText("4.748% / 0.741%")).toBeTruthy();
    expect(detail.getByText("本次估算消耗 · 历史系数")).toBeTruthy();
    expect(detail.getByText("本次估算消耗 · 本周期系数")).toBeTruthy();
    expect(detail.getByText("约 0.741%（257 条样本）")).toBeTruthy();
    expect(detail.queryByText("收到响应头")).toBeNull();
    // 没有新增行时，后台快照也能更新列表和已打开的详情。
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({
      items: [], delta: true, cursor: "updated", estimates: { [owner.id]: {
        300: { estimate_pp: 1, unconstrained_pp: 4.74758, samples: 257, historical: true }
      } }
    }));
    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(table.getByText("1% / —")).toBeTruthy();
    expect(detail.getByText("快照约束前 4.748%")).toBeTruthy();
    expect(detail.queryByText("约 0.741%（257 条样本）")).toBeNull();
  });

  it("统计卡和图表按约束后的值显示，标明历史系数和约束前的估算", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await screen.findByText("/v1/responses");
    // 柱高和读屏说明使用调整后的额度，保留原估算供对照。
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({
      as_of: 1790000100, accounts: [{ key: "account-a", cycles: [{
        minutes: 10080, start_at: 1790000000, end_at: 1790604800, requests: 10, successes: 10,
        reported: 10, estimated: 10, historical: 2, unconstrained_pp: 97.284, estimate_pp: 79.647, observed_pp: 83, usage: null
      }] }]
    }));
    fireEvent.click(screen.getByRole("button", { name: "请求统计" }));
    for (const label of ["当前 Weekly 周期", "Weekly 周期图"]) {
      const section = within(await screen.findByLabelText(label));
      expect(section.getByText(/79\.647%/)).toBeTruthy();
      expect(section.getByText(/2 次沿用历史系数.*快照约束前 97\.284%/)).toBeTruthy();
    }
    fireEvent.click(screen.getByRole("button", { name: "额度消耗" }));
    expect(screen.getByRole("button", { name: /本服务估算 79\.647%，账号观测降幅 83%/ })).toBeTruthy();
  });

  it("仅缩写 Tokens 纵轴，统计卡片和周期明细保留千分位数字", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await screen.findByText("/v1/responses");
    // 用同一账号的两种窗口覆盖百万与十亿刻度，缩短日期范围后再验证千级刻度。
    const now = new Date(2026, 11, 25, 12).getTime() / 1000;
    const cycle = (minutes: number, start: number, total: number) => ({
      minutes, start_at: start, end_at: start + minutes * 60, requests: 1, successes: 1,
      reported: 1, estimated: 0, estimate_pp: null, observed_pp: 5,
      usage: { total, input: total - 833, output: 833, cached: 0, reasoning: 0 }
    });
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({
      as_of: now, accounts: [{ key: "account-a", cycles: [
        cycle(300, now - 86400, 2623966), cycle(300, now - 3600, 173048),
        cycle(10080, now - 86400, 1250000000)
      ] }]
    }));
    fireEvent.click(screen.getByRole("button", { name: "请求统计" }));
    const chart = within(await screen.findByLabelText("5h 周期图"));
    expect(chart.getByText("2.62M")).toBeTruthy();
    expect(chart.getByText("1.31M")).toBeTruthy();
    expect(chart.getByText("0")).toBeTruthy();
    expect(within(screen.getByLabelText("Weekly 周期图")).getByText("1.25B")).toBeTruthy();
    expect(within(screen.getByLabelText("当前 Weekly 周期")).getByText("1,250,000,000")).toBeTruthy();
    fireEvent.mouseEnter(chart.getAllByRole("button")[0]);
    expect(chart.getByText(/Tokens 2,623,966/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("图表日期范围"), { target: { value: "1" } });
    expect(within(screen.getByLabelText("5h 周期图")).getByText("173.05K")).toBeTruthy();
  });

  it("整页切换请求统计，按账号查看各轮用量后恢复日志筛选与滚动位置", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    const logs = await screen.findByLabelText("日志账号筛选");
    await screen.findByText("/v1/responses");
    chooseAccount(logs, /…ount-a/);
    fireEvent.change(screen.getByLabelText("日志状态筛选"), { target: { value: "success" } });
    fireEvent.change(screen.getByPlaceholderText("搜索日志"), { target: { value: "responses" } });
    fireEvent.scroll(screen.getByRole("table"), { target: { scrollTop: 144, scrollLeft: 90 } });
    fireEvent.click(screen.getByRole("button", { name: "请求统计" }));
    expect(screen.queryByRole("table")).toBeNull();
    const account = await screen.findByLabelText("统计账号") as HTMLButtonElement;
    expect(account.value).toBe("account-a");
    const current = within(screen.getByLabelText("当前 5h 周期"));
    expect(current.getByText("173,048")).toBeTruthy();
    expect(current.getByText("—")).toBeTruthy();
    expect(current.getByText("覆盖 0/1 次成功请求")).toBeTruthy();
    expect(within(screen.getByLabelText("当前 Weekly 周期")).getByText("0%")).toBeTruthy();
    const chart = within(screen.getByLabelText("5h 周期图"));
    expect(chart.getAllByRole("button")).toHaveLength(2);
    expect(chart.getByRole("button", { name: /当前 5h.*输入 172,215，输出 833/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "额度消耗" }));
    fireEvent.mouseEnter(chart.getAllByRole("button")[0]);
    expect(chart.getByText("本服务估算 0.013%（覆盖 1/2）")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "请求次数" }));
    fireEvent.focus(chart.getByRole("button", { name: /当前 5h.*成功 1，失败 0/ }));
    expect(chart.getByText("请求 1 次 · 成功 1 次")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("图表日期范围"), { target: { value: "1" } });
    // 日期变化后图表重新定位到所选范围内的最后一轮，跨天的周窗口仍然可见。
    expect(within(screen.getByLabelText("5h 周期图")).getAllByRole("button")).toHaveLength(1);
    expect(within(screen.getByLabelText("Weekly 周期图")).getAllByRole("button")).toHaveLength(1);
    chooseAccount(account, /…ount-b/);
    expect(screen.queryByLabelText("5h 周期图")).toBeNull();
    expect(screen.getByLabelText("Weekly 周期图")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "返回请求日志" }));
    expect((screen.getByLabelText("日志账号筛选") as HTMLButtonElement).value).toBe("account-a");
    expect((screen.getByLabelText("日志状态筛选") as HTMLSelectElement).value).toBe("success");
    expect(screen.getByDisplayValue("responses")).toBeTruthy();
    expect(screen.getByRole("table").scrollTop).toBe(144);
    expect(screen.getByRole("table").scrollLeft).toBe(90);
    // 返回时基于原游标立即补齐新增行，保留阅读位置。
    expect(capturedRequests.filter((r) => r.url.startsWith("/admin/requests?")).map((r) => r.url)).toEqual([
      "/admin/requests?limit=1000", "/admin/requests?limit=1000&cursor=logs%3A1"
    ]);
  });

  it("自定义日期只筛选相交周期，刷新保留账号，缺少边界时提示而不补零", async () => {
    // 日志未选账号时优先展示有周期的账号。没有窗口时不能沿用上个账号的图。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await screen.findByText("/v1/responses");
    fireEvent.click(screen.getByRole("button", { name: "请求统计" }));
    const account = await screen.findByLabelText("统计账号") as HTMLButtonElement;
    expect(account.value).toBe("account-b");
    chooseAccount(account, /…ount-a/);
    fireEvent.change(screen.getByLabelText("图表日期范围"), { target: { value: "custom" } });
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-12-24" } });
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-12-24" } });
    expect(within(screen.getByLabelText("5h 周期图")).getByText("请求 3 次 · 成功 2 次")).toBeTruthy();
    expect(within(screen.getByLabelText("Weekly 周期图")).getAllByRole("button")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await screen.findByRole("button", { name: "刷新" });
    expect(account.value).toBe("account-a");
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-12-23" } });
    expect(screen.getByRole("alert").textContent).toContain("结束日期不能早于开始日期");
    chooseAccount(account, /…ount-c/);
    expect(screen.getByText(/该账号暂无可识别的额度周期/)).toBeTruthy();
    expect(screen.queryByLabelText("Weekly 周期图")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "请求日志" }));
    expect(screen.getByRole("table")).toBeTruthy();
    expect(capturedRequests.filter((r) => r.url.startsWith("/admin/requests?"))).toHaveLength(2);
  });

  it("日志每十秒合并增量，保留筛选、阅读位置和已打开的详情", async () => {
    const owner = requestLogItems[1];
    requestLogsResponse = Array.from({ length: 40 }, (_, n) => ({ ...owner, id: String(n), path: `/log/${n}` }));
    render(<App />);
    await screen.findByRole("button", { name: "请求日志" });
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "请求日志" })));
    const table = screen.getByRole("table");
    chooseAccount(screen.getByLabelText("日志账号筛选"), /…ount-a/);
    fireEvent.scroll(table, { target: { scrollTop: 151, scrollLeft: 99 } });
    fireEvent.click(within(table).getByText("/log/3"));
    const fetch = vi.mocked(globalThis.fetch);
    // 新增两条，只有一条匹配筛选，向下补偿一行并保留行内偏移。
    fetch.mockResolvedValueOnce(Response.json({
      delta: true, cursor: "next", items: [
        { ...owner, id: "new", path: "/new" },
        { ...owner, id: "other", path: "/other", account_key: "account-b" }
      ]
    }));
    await act(() => vi.advanceTimersByTimeAsync(9999));
    expect(within(table).queryByText("/new")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(within(table).getByText("/new")).toBeTruthy();
    expect(within(table).queryByText("/other")).toBeNull();
    expect(table.scrollTop).toBe(199);
    expect(table.scrollLeft).toBe(99);
    expect(screen.getByRole("dialog", { name: "请求详情" })).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    const updated = screen.getByText(/每 10 秒刷新/).textContent;
    fetch.mockRejectedValueOnce(new Error("暂时断开"));
    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(screen.getByRole("alert").textContent).toContain("暂时断开");
    expect(screen.getByText(/每 10 秒刷新/).textContent).toBe(updated);
    expect(within(table).getByText("/new")).toBeTruthy();
    fireEvent.scroll(table, { target: { scrollTop: 0 } });
    fetch.mockResolvedValueOnce(Response.json({
      delta: true, cursor: "last", items: [{ ...owner, id: "latest", path: "/latest" }]
    }));
    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(fetch.mock.calls.at(-1)?.[0]).toBe("/admin/requests?limit=1000&cursor=next");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(within(table).getByText("/latest")).toBeTruthy();
    expect(table.scrollTop).toBe(0);
  });

  it("慢轮询不重叠，切换加载范围会取消旧请求并忽略迟到结果", async () => {
    render(<App />);
    await screen.findByRole("button", { name: "请求日志" });
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "请求日志" })));
    const fetch = vi.mocked(globalThis.fetch);
    let finish!: (response: Response) => void;
    fetch.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const calls = fetch.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(fetch.mock.calls.length).toBe(calls + 1);
    const pending = fetch.mock.calls.at(-1)?.[1]?.signal;
    expect(pending?.aborted).toBe(false);
    requestLogsResponse = [{ ...requestLogItems[1], path: "/new-range" }];
    await act(async () => {
      fireEvent.change(screen.getByLabelText("日志加载数量"), { target: { value: "500" } });
    });
    expect(pending?.aborted).toBe(true);
    expect(fetch.mock.calls.at(-1)?.[0]).toBe("/admin/requests?limit=500");
    // 模拟不理会取消信号的旧响应，不能写回筛选前的数据。
    await act(async () => finish(Response.json({ items: requestLogItems })));
    expect(screen.getByText("/new-range")).toBeTruthy();
  });

  it("统计每三十秒刷新，标签隐藏和离开页面时停止，恢复后立即更新", async () => {
    // 仅替换时钟和文档可见性，不触发真实网络访问。
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await screen.findByText("/v1/responses");
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "请求统计" })));
    const account = screen.getByLabelText("统计账号") as HTMLButtonElement;
    chooseAccount(account, /…ount-a/);
    fireEvent.change(screen.getByLabelText("图表日期范围"), { target: { value: "all" } });
    fireEvent.click(screen.getByRole("button", { name: "额度消耗" }));
    const counts = () => capturedRequests.filter((r) => r.url === "/admin/requests/statistics").length;
    await act(() => vi.advanceTimersByTimeAsync(29999));
    expect(counts()).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(counts()).toBe(2);
    expect(account.value).toBe("account-a");
    expect(screen.getByDisplayValue("全部周期")).toBeTruthy();
    expect(screen.getByRole("button", { name: "额度消耗" }).getAttribute("aria-pressed")).toBe("true");
    expect(capturedRequests.filter((r) => r.url.includes("requests?"))).toHaveLength(1);
    hidden.mockReturnValue(true);
    fireEvent(document, new Event("visibilitychange"));
    await act(() => vi.advanceTimersByTimeAsync(60000));
    expect(counts()).toBe(2);
    hidden.mockReturnValue(false);
    await act(async () => { fireEvent(document, new Event("visibilitychange")); });
    expect(counts()).toBe(3);
    vi.mocked(globalThis.fetch).mockRejectedValueOnce(new Error("统计读取失败"));
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(screen.getByRole("alert").textContent).toBe("统计读取失败");
    expect(screen.getByLabelText("5h 周期图")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "聊天" }));
    await act(() => vi.advanceTimersByTimeAsync(60000));
    expect(counts()).toBe(3);
  });

  it("组合筛选账号、状态和关键字，同步统计及滚动位置", async () => {
    // 改名前的失败请求应跟随同一个账号，切换筛选后关闭旧详情。
    const [missing, owner] = requestLogItems;
    requestLogsResponse = [
      owner,
      { ...owner, id: "failed", account_alias: "旧名称", status_code: 503, usage: null, path: "/v1/failed" },
      { ...owner, id: "other", account_key: "account-b", account_alias: "账号 B", path: "/v1/other" },
      missing
    ];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    const account = await screen.findByRole("combobox", { name: "日志账号筛选" });
    await screen.findByText("/v1/other");
    const table = screen.getByRole("table", { name: "请求日志表格" });
    fireEvent.scroll(table, { target: { scrollTop: 144 } });
    fireEvent.click(within(table).getByText("/v1/other"));
    expect(await screen.findByRole("dialog", { name: "请求详情" })).toBeTruthy();
    chooseAccount(account, /…ount-a/);
    expect(table.scrollTop).toBe(0);
    expect(screen.queryByRole("dialog", { name: "请求详情" })).toBeNull();
    expect(screen.getByText("2 条记录，1 条成功，20 tokens")).toBeTruthy();
    expect(within(table).queryByText("/v1/other")).toBeNull();
    expect(within(table).queryByText("/v1/chat/completions")).toBeNull();
    const status = screen.getByLabelText("日志状态筛选");
    fireEvent.change(status, { target: { value: "failed" } });
    expect(screen.getByText("1 条记录，0 条成功，0 tokens")).toBeTruthy();
    const search = screen.getByPlaceholderText("搜索日志");
    fireEvent.change(search, { target: { value: "/v1/responses" } });
    expect(within(table).queryAllByRole("cell")).toHaveLength(0);
    fireEvent.change(search, { target: { value: "旧名称" } });
    expect(within(table).getByText("/v1/failed")).toBeTruthy();
    fireEvent.change(search, { target: { value: "" } });
    fireEvent.change(status, { target: { value: "all" } });
    chooseAccount(account, /全部账号/);
    expect(screen.getByText("4 条记录，3 条成功，80 tokens")).toBeTruthy();
    expect(capturedRequests.filter((request) => request.url.startsWith("/admin/requests"))).toHaveLength(1);
  });

  it("仅列出登录账号，区分同名套餐，账号失效时回到全部", async () => {
    // 旧别名和无标识日志不应成为菜单项，切换加载数量后仍保留有效选择。
    const owner = requestLogItems[1];
    requestLogsResponse = [
      owner,
      { ...owner, id: "second", account_key: "account-b", path: "/second" },
      { ...owner, id: "legacy", account_alias: "历史账号", account_key: null, path: "/legacy" }
    ];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await screen.findByText("/second");
    const filter = screen.getByLabelText("日志账号筛选") as HTMLButtonElement;
    fireEvent.click(filter);
    expect(within(screen.getByRole("listbox")).getAllByRole("option")).toHaveLength(3);
    expect(screen.queryByRole("option", { name: /历史账号/ })).toBeNull();
    expect(screen.getByRole("option", { name: /owner@example.com.*plus.*…ount-a/i })).toBeTruthy();
    fireEvent.click(screen.getByRole("option", { name: /owner@example.com.*pro.*…ount-b/i }));
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getByText("/second")).toBeTruthy();
    requestLogsResponse = [owner];
    fireEvent.change(screen.getByLabelText("日志加载数量"), { target: { value: "100" } });
    await waitFor(() => expect(screen.queryByText("/second")).toBeNull());
    expect(filter.value).toBe("account-b");
    logAccounts = [loggedIn[0]];
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    expect(await screen.findByText("/v1/responses")).toBeTruthy();
    expect(filter.value).toBe("all");
  });

  it("统计菜单支持键盘和点外关闭，刷新后移除已注销账号并处理空列表", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    await screen.findByText("/v1/responses");
    chooseAccount(screen.getByLabelText("日志账号筛选"), /…ount-a/);
    fireEvent.click(screen.getByRole("button", { name: "请求统计" }));
    const control = await screen.findByLabelText("统计账号") as HTMLButtonElement;
    fireEvent.keyDown(control, { key: "Enter" });
    expect(within(screen.getByRole("listbox")).getByRole("option", { selected: true }).textContent).toContain("…ount-a");
    fireEvent.keyDown(control, { key: "Home" });
    fireEvent.keyDown(control, { key: "Enter" });
    expect(control.value).toBe("account-b");
    fireEvent.keyDown(control, { key: "ArrowDown" });
    fireEvent.keyDown(control, { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.click(control);
    fireEvent.pointerDown(document.body);
    expect(screen.queryByRole("listbox")).toBeNull();
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({
      as_of: 1790000100, accounts: [{ ...loggedIn[0], cycles: [] }]
    }));
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() => expect(control.value).toBe("account-a"));
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({ as_of: 1790000100, accounts: [] }));
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    expect(await screen.findByText("暂无已登录账号")).toBeTruthy();
    expect(screen.queryByLabelText("统计账号")).toBeNull();
  });

  it("按本地时区在同一单元格展示日期和时间，跨日时与详情保持一致", async () => {
    // 从本地午夜两侧生成真实 UTC 时间戳，测试不依赖运行机器的时区。
    requestLogsResponse = [
      { ...requestLogItems[0], timestamp: new Date(2026, 0, 2, 0, 3, 4).toISOString() },
      { ...requestLogItems[1], timestamp: new Date(2026, 0, 1, 23, 59, 59).toISOString() }
    ];
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    const stamp = await screen.findByRole("cell", { name: "2026-01-02 00:03:04" });
    expect(stamp.classList.contains("log-timestamp")).toBe(true);
    expect(screen.getByRole("cell", { name: "2026-01-01 23:59:59" })).toBeTruthy();
    expect(stamp.closest<HTMLElement>('[role="row"]')?.style.height).toBe("48px");
    fireEvent.click(stamp);
    const dialog = await screen.findByRole("dialog", { name: "请求详情" });
    expect(within(dialog).getByText("2026-01-02 00:03:04")).toBeTruthy();
  });

  it("closes the request detail drawer from the close button and backdrop", async () => {
    // 关闭按钮和遮罩都应清除当前选择，避免抽屉残留在其他日志筛选结果上。
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    fireEvent.click(await screen.findByText("/v1/responses"));
    await screen.findByRole("dialog", { name: "请求详情" });

    fireEvent.click(screen.getByRole("button", { name: "关闭请求详情" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "请求详情" })).toBeNull());

    fireEvent.click(screen.getByText("/v1/responses"));
    await screen.findByRole("dialog", { name: "请求详情" });
    fireEvent.mouseDown(screen.getByTestId("request-log-drawer-backdrop"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "请求详情" })).toBeNull());
  });

  it("跟随日志表格的可见高度增减渲染行，滚动到底部后能切换页面", async () => {
    // jsdom 不计算布局，模拟表头、表格净高度以及筛选栏换行产生的尺寸通知。
    let notifyResize: () => void;
    const observe = vi.fn();
    const disconnect = vi.fn();
    vi.stubGlobal("ResizeObserver", class {
      constructor(callback: () => void) { notifyResize = callback; }
      observe = observe;
      disconnect = disconnect;
    });
    requestLogsResponse = Array.from({ length: 100 }, (_, index) => ({
      ...requestLogItems[0], id: `height_${index}`, path: `/log/${index}`
    }));
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));
    const table = await screen.findByRole("table", { name: "请求日志表格" });
    expect(observe).toHaveBeenCalledWith(table);
    await within(table).findByText("/log/0");
    const header = within(table).getByRole("columnheader", { name: "时间" }).parentElement!;
    Object.defineProperty(header, "offsetHeight", { value: 48 });
    let height = 48 + 30 * 48;
    Object.defineProperty(table, "clientHeight", { get: () => height });
    act(() => notifyResize());
    expect(within(table).getByText("/log/29")).toBeTruthy();
    expect(within(table).queryByText("/log/39")).toBeNull();

    height = 48 + 6 * 48;
    act(() => notifyResize());
    expect(within(table).queryByText("/log/29")).toBeNull();
    fireEvent.scroll(table, { target: { scrollTop: 94 * 48 } });
    expect(within(table).getByText("/log/99")).toBeTruthy();
    expect(within(table).queryByText("/log/0")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "看板" }));
    expect(disconnect).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "请求日志" }));
    expect(await screen.findByText("/log/0")).toBeTruthy();
  });

  it("selects the request log count and virtualizes large results", async () => {
    // 即使选择全部，页面也只创建视口附近的日志行。
    requestLogsResponse = Array.from({ length: 3000 }, (_, index) => ({
      ...requestLogItems[index % requestLogItems.length],
      id: `large_${index}`,
      request_id: `resp_large_${index}`
    }));
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "请求日志" }));

    const limitSelect = (await screen.findByLabelText("日志加载数量")) as HTMLSelectElement;
    expect(limitSelect.value).toBe("1000");
    await waitFor(() => {
      expect(screen.getAllByRole("row").length).toBeLessThan(50);
    });

    fireEvent.change(limitSelect, { target: { value: "5000" } });
    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/requests?limit=5000")).toBe(true);
    });

    fireEvent.change(limitSelect, { target: { value: "all" } });
    await waitFor(() => {
      expect(capturedRequests.some((request) => request.url === "/admin/requests?limit=all")).toBe(true);
    });
    expect(screen.getAllByRole("row").length).toBeLessThan(50);
  });
});
