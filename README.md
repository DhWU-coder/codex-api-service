# codex-api-service

[English README](README_en.md)

本项目把本机 Codex OAuth 登录封装成 OpenAI-compatible API 服务，默认监听：

```text
http://127.0.0.1:1219/v1
```

支持：

- `GET /v1/models`
- `POST /v1/chat/completions`
- `POST /v1/responses`
- `POST /anthropic/messages`
- `POST /anthropic/v1/messages`
- `GET /anthropic/v1/models`
- `GET /ui` 本地控制台
- `GET /admin/health` 控制台运行状态
- `GET /admin/models` 控制台模型目录
- `GET /admin/oauth/accounts/{account_key}/activation-history` 查询账号启停记录
- `POST /admin/oauth/accounts/{account_key}/refresh` 手动刷新指定账号额度
- `POST /admin/oauth/accounts/{account_key}/models/refresh` 刷新指定账号的模型目录
- 非流式和 `stream: true` 流式 SSE
- 成功响应后写入 `.codex-usage/usage.jsonl`

## 安装依赖

```bash
source .venv/bin/activate
pip install -e ".[dev]"
```

### 全局使用 CLI

上面的 editable install 会把 `codex-api-service` 命令安装到项目的 `.venv/bin`。如果希望在未激活虚拟环境时也能从任意目录调用，可以在项目根目录创建一个用户级符号链接：

```bash
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/.venv/bin/codex-api-service" "$HOME/.local/bin/codex-api-service"
```

确认 `~/.local/bin` 已加入 shell 的 `PATH`，然后验证：

```bash
command -v codex-api-service
codex-api-service --help
```

该方式只暴露一个 CLI 命令，不会把项目虚拟环境中的 `python`、`pip` 等其他程序加入全局 `PATH`。符号链接仍依赖当前项目路径和 `.venv`；如果移动项目或删除虚拟环境，需要先用 `unlink "$HOME/.local/bin/codex-api-service"` 删除失效链接，再从新的项目根目录重新创建。

## Codex OAuth

服务会把多个账号隔离保存在项目的 `.codex-oauth/` 目录，并自动导入已有 Codex OAuth 文件，默认位置是 `~/.codex/auth.json`。同步时按凭据中的真实账号标识归档，不会用当前 CLI 账号覆盖另一个项目账号。

各账号的 `auth.json` 会持久保留，正常停止或重启服务不需要重新登录。额度查询会复用每个账号的 Codex app-server，并通过 `CODEX_SQLITE_HOME` 把日志、目标和记忆等 SQLite 运行状态放入服务临时目录；服务关闭时只清理该临时目录，不会删除账号凭据、注册表或项目响应绑定。

你可以先完成 Codex 登录：

```bash
codex
```

也可以在 Web 控制台的“OAuth 账号”页直接发起浏览器登录或设备码登录。OAuth 目录已被 Git 忽略，认证文件只允许当前用户读写。

同一账号的 Web 和 CLI 授权分别保存在 `authorizations/web-oauth/auth.json` 和 `authorizations/codex-cli/auth.json`，只作为一个账号调度。优先选择实际更新较新的凭据；重复同步同一 CLI 凭据不会提高优先级，也不会覆盖服务已经刷新的令牌。账号页显示当前来源、各授权状态和更新时间。旧版本的单份凭据自动迁移，已被覆盖的历史授权需要重新登录补齐。

正常过期先刷新原来源。明确认证失败时，在尚未输出流式事件的前提下，先尝试同一账号的另一份授权。绑定会话遇到认证失败时只在同一账号内回退。两份凭据都不可用时才退出轮换池，相同凭据不重复尝试，失效记录跨重启保留。两份授权共享账号额度，额度耗尽、临时限流和上游 5xx 不触发同账号的授权切换。

普通请求按周额度统一计算权重。Weekly 满额计为 `1`，5h 满额计为 `0.25`。每个窗口的速率为 `满额系数 × 剩余比例 ÷ 距重置分钟数`。同时有两个窗口时取较小速率，只有一个窗口时用该窗口的速率。重置时间缺失时按完整周期估算，剩余时间最少按 1 分钟计算。任一窗口耗尽时暂停分配，刷新确认恢复后再入池。账号详情展示各窗口的折算过程和当前限制权重的窗口。

平滑加权轮询使用 `速率 × 套餐系数 × 自定义倍率`。Pro 套餐系数为 `1.0`，Plus、Business 和未知套餐系数为 `0.05`。例如 5h 剩余 18% 折合周额度 4.5%，距重置 180 分钟时速率为每分钟 0.025%。若 Weekly 剩余 35%，距重置 8400 分钟，周速率约为每分钟 0.00417%，因此按周速率分配。

通过 `/v1/responses` 续接时，服务根据 `previous_response_id`、推理项的 `rs_…` 标识或 `encrypted_content` 的哈希选择当前绑定账号。绑定记录在响应完成后写入，有效期为 30 天，重启后保留。服务只保存索引、内部标识和过期时间。`previous_response_id` 仅供本地路由，客户端仍需提供完整上下文。

当绑定账号的 5h 或 Weekly 归零，或上游明确报告用量耗尽时，服务自动按权重选择另一个已启用且支持原模型的账号。仅在上游还没开始输出时接续。新账号会收到客户端回传的可见对话、指令和配对完整的函数或自定义工具调用及结果，沿用原模型与推理设置。旧账号的加密推理项不会转发。新响应完成后，后续轮次沿用新账号。临时限流、登录失效、手动停用或账号删除均不触发会话换号。

如果请求携带了绑定标识，但所有标识都查不到有效账号，服务会尝试用客户端回传的可见历史自动重建。至少要有用户消息和后续的助手回复或完整工具调用与结果。重建时服务移除旧推理项和私有标识，按原模型和权重选择账号。成功后，旧标识只用来定位接续账号，不会被登记为该账号生成的推理项。

只有本轮增量、工具调用未配对、依赖加密压缩历史或原账号文件引用时，服务无法重建对话。此时返回 409，客户端可以补齐历史或发起新会话。不同账号的历史互相冲突、上一轮响应无法确认且另有已知推理绑定时也会返回 409。没有可用备用账号时提示等待额度重置，备用账号没有原模型时保留模型错误。已开始的流通过 SSE 错误事件提示。原账号仍返回 `invalid_encrypted_content` 时，请检查推理项是否完整。

点击“OAuth 账号”或“额度状态”中的账号详情，可查看该账号当前授权列出的模型、上次成功查询时间及临时暂停项。点击“刷新模型”只查询这个账号。服务使用推理地址同一上游的 `/models` 接口，要求配置的地址以 `/responses` 结尾。启用账号每 5 分钟刷新一次，切换授权后重新查询。查询失败时标为“未知”，1 分钟后重试，同一授权上次成功的目录最多用于调度 30 分钟。目录查询不会发送生成请求。

`/v1/models` 和 `/anthropic/v1/models` 汇总可调度账号的模型。请求先按模型筛选账号，再按原有权重分配。若上游返回 `model_not_found`，仅该账号当前授权的这个模型暂停 10 分钟，刷新目录不会提前解除。未绑定且尚未输出的请求会尝试其他支持同一模型的账号。没有匹配模型时返回 `model_not_found`，无法确认目录时返回 `model_catalog_unavailable`。此类缓存和暂停记录保存在内存中，重启后重新查询。

在“OAuth 账号 → 权重设置”中可为每个账号输入自定义权重倍率（范围 `0.000001` 至 `1000000`，支持小数），或选择快捷倍率。默认 `1×` 保持原自动调度，最终权重等于自动权重乘以倍率。例如 `1.25×` 增强分配倾向、`0.3×` 降低分配倾向；这不是固定请求百分比。保存后立即更新权重和预计占比，重启、重新登录或同步授权均保留设置，点击“恢复默认（1×）”可恢复原基准。倍率不绕过认证、限流、并发和绑定响应链；停止分配请使用“停用”。管理接口 `PATCH /admin/oauth/accounts/{account_key}` 支持 JSON 字段 `weightMultiplier`。

凭据缺失或认证失败的账号会标记为“需要重新登录”，保留启用设置但退出轮换池。
普通请求在尚未输出流式事件时自动尝试其他可用账号；绑定响应链遇到认证失效时返回 409，不会因认证失效切换账号。
没有可用账号时返回 503（`oauth_accounts_unavailable`；已经开始的 SSE 通过错误事件返回）。
临时额度读取失败不会被误判为登录失效；旧额度结果、服务重启或重复同步同一份失效凭据也不会解除认证隔离。
账号重新登录并写入新的未过期凭据后可恢复调度，隔离记录仅保存令牌指纹，不保存令牌正文。

“OAuth 账号”和“额度状态”页按账号展示上次成功时间、连续失败次数和脱敏原因。前两轮失败以黄色提示自动重试，沿用缓存并在 30 秒后重试。连续失败 3 轮或后台超过计划刷新时间 30 秒仍未更新时，以红色标记旧数据。首次读取还没有缓存时会单独说明。收到有效额度响应头或刷新成功后清除提示。切换授权和重启会重置计数，所有授权失效时优先提示重新登录。

## 配置

公开仓库只提供 `config_example.yaml`。本机使用时复制一份为 `config.yaml`，这个文件默认会被 `.gitignore` 忽略，避免把本地密钥、路径或个人配置提交出去。

```bash
cp config_example.yaml config.yaml
```

如果删除或缺失 `config.yaml`，服务会使用内置默认值。

常用字段：

```yaml
server:
  host: 127.0.0.1
  port: 1219

api:
  local_api_key:

codex:
  default_model: gpt-5.5
  model_request_defaults:
    gpt-5.5:
      reasoning_effort: high
      fast_mode: true

usage:
  enabled: true
  path: .codex-usage/usage.jsonl
  source: codex-api-service
  channel: Codex API Service
  provider: openai-codex
  auth: codex-oauth
  api_surface: chatgpt-codex-responses

auth:
  import_auth_path:
  account_store_path: .codex-oauth

concurrency:
  global_max:
  queue_timeout_seconds: 600
```

每个账号还可以在“OAuth 账号”页单独设置最大并发数。全局和账号并发默认均不限制；达到上限后请求最多排队 600 秒。
“配置”页的账户调度策略可以切换单账户或多账户模式，启停状态会与“OAuth 账号”页同步；“账户并发负载”页每秒展示各账号实时并发和等待队列数量。

手动停用后，同一账号重新登录、同步凭据、刷新页面或重启服务都会保留停用状态。停用账号不参与请求分配，权重和预计占比均为零。后台仍按与启用账号相同的频率自动查询额度。在停用账号卡片点击“刷新额度”可单独查询一次。点击账号名称，展开“启停记录”可查看变更时间、前后状态、操作来源和直连客户端 IP。注册表保留全局最近 500 条变更，删除账号时一并清除其记录。

管理客户端应将读取账号列表时的 `dispatchRevision` 随启停 PATCH 和调度 PUT 提交。版本冲突会返回 409，需重新读取账号并核对选择。旧版不传版本的启停 PATCH 和调度 PUT 无法重新启用停用账号。

也可以用环境变量临时设置本地 API key：

```bash
export CODEX_API_SERVICE_KEY=local-secret
```

## 最简单启动方式

在项目目录执行：

```bash
source .venv/bin/activate
python -m codex_api_service.app
```

看到 `Uvicorn running on http://127.0.0.1:1219` 就表示启动了。这个方式会占住当前终端，关闭终端服务就停。
启动时也会打印可复制地址；如果 `server.host` 是 `0.0.0.0`，还会额外打印实际外部访问地址：

```text
Codex API Service starting
  Server:      http://127.0.0.1:1219
  Local API:   http://127.0.0.1:1219/v1
  Local UI:    http://127.0.0.1:1219/ui
  Health:      http://127.0.0.1:1219/health
```

另开一个终端检查：

```bash
curl http://127.0.0.1:1219/health
curl http://127.0.0.1:1219/v1/models
curl http://127.0.0.1:1219/admin/models
```

启动前查看有效配置，输出不会包含密钥：

```bash
codex-api-service --print-config
```

## 后台服务管理

`codex-api-service` 会自动使用当前系统的用户级后台服务：macOS 使用 launchd，Ubuntu/Linux 使用 systemd user service，Windows 使用当前用户的计划任务，不需要手动执行平台脚本。

启动后台服务；`start` 和 `run` 语义相同：

```bash
codex-api-service start
codex-api-service run
```

停止后台进程但保留服务注册和登录自启配置；`stop` 和 `end` 语义相同：

```bash
codex-api-service stop
codex-api-service end
```

重启已注册的后台服务：

```bash
codex-api-service restart
```

停止并删除后台服务注册：

```bash
codex-api-service uninstall
```

直接执行不带参数的 `codex-api-service` 只显示帮助。后台 runner 会优先使用项目 `.venv`；如果找不到虚拟环境，会打印 `WARNING` 并回退到全局 Python。

`start`、`run` 和 `restart` 会按照有效配置打印访问地址。当 `server.host` 为 `0.0.0.0` 时，会额外打印可复制的 `External API` 和 `External Console`。这些地址表示局域网或当前网络接口可访问，并不等于已经完成公网端口映射或 HTTPS 配置。外部监听时建议配置 `api.local_api_key`。

控制台的“连接端口”页展示本地和局域网 IP、端口、API Base URL、控制台、健康检查及模型列表地址，可逐项复制。点击“刷新”重新检测当前局域网地址；未开放局域网监听或检测不到 IP 时显示原因。其他服务填写 API Base URL，浏览器查看页面使用控制台地址。

后台日志位置：

- macOS：`./logs/launchd.out.log` 和 `./logs/launchd.err.log`
- Windows：`.\logs\windows.out.log` 和 `.\logs\windows.err.log`
- Ubuntu/Linux：systemd 用户日志

## 本地控制台

服务启动后打开：

```text
http://127.0.0.1:1219/ui
```

控制台包含三个页面：

- 聊天：直接用本服务的 `/v1/chat/completions` 流式聊天。
- 请求日志按浏览器本地时区单行显示日期和时间。可在已加载的记录中组合筛选账号、状态和关键词，顶部统计随筛选结果更新。选择加载数量“全部”可查更早的记录。
- 搜索“换号”可以定位成功接续的请求。悬停接口旁的“换号”标记或打开请求详情，可查看来源账号、目标账号和耗尽窗口。请求数、Tokens 和额度归实际完成请求的账号。
- 搜索“自动重建”可定位成功重建的请求。打开新记录的“请求详情 → 绑定诊断”，可查看上一轮响应是否命中、输入推理索引的命中数、未重建原因、输出是否带推理项及绑定写入结果。推理 ID 和密文分别计数，同一索引去重。未选中账号的 409 可在“全部账号”下查找。
- “已过期”需要有过期记录。“曾写入失败”需要精确匹配此前写入失败的输出索引。搜索“写入失败”，在“绑定诊断”查看失败时间、错误分类和账号，点击“查看原请求日志”可打开尚未清理且账号可见的原记录。原记录无需在当前加载范围内。证据不足时不推断原因，旧日志不补录。
- 请求日志和请求统计的账号菜单只列出已登录账号，用套餐和标识末六位区分同名账号。限额和手动停用不影响查看，授权失效时隐藏相关记录，重新登录后恢复。缺少账号标识的记录可在“全部账号”中查看。
- **删除 OAuth 账号会同时清空该账号在本项目的请求和用量日志，无法撤销。** 旧用量按唯一的请求 ID 匹配，归属不明的记录会保留。账号有在途请求时，请等请求结束后再删除。自动同步会跳过已删除账号，可通过“同步当前登录”或重新登录手动添加。
- 点击日志标题旁的「请求统计」，按账号查看每个 5h（如有）和 Weekly 周期的 Tokens、额度消耗和请求次数。统计读取完整日志，不受列表加载条数限制。日期筛选保留与所选日期相交的完整周期，每次重置后单独计数。
- 请求日志每 10 秒检查新增记录，请求统计每 30 秒更新。离开页面或隐藏标签时暂停，返回时立即刷新。按钮旁显示上次成功更新时间。刷新失败会保留原有数据并在下一轮重试。
- 配置：编辑默认模型、usage、认证路径和 API key。
- 模型配置：按可调度账号的模型目录为每个真实模型设置默认 reasoning effort 和快速模式。
- 状态条：展示 OAuth、模型请求配置、usage 写入和 Codex CLI 版本状态。

聊天区支持 Markdown fenced code block 展示和代码块复制。

公开仓库不提交 `codex_api_service/static/ui/` 构建产物。首次克隆或修改 `frontend/` 源码后，需要重新构建控制台：

```bash
npm --prefix frontend install
npm --prefix frontend run build
```

## OpenAI SDK 示例

调用方未显式传参时，服务使用 `codex.model_request_defaults` 中对应真实模型的缺省值；未配置的模型固定使用
`reasoning_effort="medium"` 且关闭快速模式。请求体可以用 `reasoning_effort`、`reasoning.effort`、
`fast_mode` 或 `service_tier` 临时覆盖模型缺省值。
服务会把快速模式映射成当前 Codex OAuth backend 可用的 `service_tier="priority"`。

兼容层会接收 OpenAI SDK 常见参数。`temperature`、`top_p`、`max_tokens`、
`max_output_tokens`、`response_format`、`stop`、`seed` 和 penalty 等 Codex OAuth backend
当前不支持的采样或格式参数会在本地忽略，避免上游返回 `Unsupported parameter`。

`/v1/chat/completions` 支持在用户消息的 `content` 数组中传图片，无需单独的图片接口：
`{"type":"image_url","image_url":{"url":"https://example.com/image.png","detail":"high"}}`。
`url` 可以是图片 URL 或 `data:image/png;base64,...` 等 Base64 Data URL；
可与 `{"type":"text","text":"请描述图片"}` 混排，也支持多图和纯图片消息。
代理按原顺序转换为 Responses `input_image`，保留图片地址及显式 `detail`，流式与非流式一致。
`detail` 支持 `auto`、`low`、`high`、`original`（实际可用值取决于模型）；省略时使用上游默认值。
图片参数结构错误会在调用上游前返回 HTTP 400（`invalid_request_error` / `invalid_image`），不会丢弃图片后继续请求。
图片内容有效性与远程地址可访问性由上游校验，代理不会下载或解码图片。

`/v1/chat/completions` 支持 function tools：`tools`、`tool_choice` 和布尔型
`parallel_tool_calls` 会转换成 Codex Responses payload；历史 assistant `tool_calls` 与
`role="tool"` 消息会转换成 `function_call` 和 `function_call_output`。模型调用工具时，
非流式响应返回 `message.tool_calls`，流式响应返回 `delta.tool_calls` 并以
`finish_reason="tool_calls"` 结束该轮。

`/v1/responses` 同样支持 function tools：可直接传 Responses 原生的
`{"type":"function","name":"...","parameters":{...}}`，也兼容 Chat 的嵌套 `function` 格式；
`tool_choice` 支持 `auto`、`required`、`none` 和指定函数，两种接口均转发布尔型 `parallel_tool_calls`。
非流式响应保留上游 `output` 中的 `function_call`、推理项和消息；纯工具调用时 `output_text` 为空，
调用方应遍历 `response.output` 获取 `call_id`、`name` 和 `arguments`。
流式响应转发 `response.output_item.*` 和 `response.function_call_arguments.*` 事件。
函数由调用方执行，结果使用匹配 `call_id` 的 `function_call_output` 放入下一轮 `input`；
手动回传历史时，应一并保留上一轮的工具调用和推理项。

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:1219/v1",
    api_key="local-secret",  # 未配置 local_api_key 时可以填任意字符串。
)

response = client.chat.completions.create(
    model="gpt-5.5",
    messages=[{"role": "user", "content": "你好，介绍一下你自己"}],
    extra_body={"fast_mode": False},  # 显式参数优先；不填则使用该模型的 Web/YAML 缺省值。
)

print(response.choices[0].message.content)
```

流式：

```python
stream = client.chat.completions.create(
    model="gpt-5.5",
    messages=[{"role": "user", "content": "写一个 Python 快排"}],
    stream=True,
    stream_options={"include_usage": True},
)

for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="")
```

Responses API：

```python
response = client.responses.create(
    model="gpt-5.5",
    input="用三句话解释 Codex OAuth 本地代理服务",
)

print(response.output_text)
```

Anthropic Messages API：

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="http://127.0.0.1:1219/anthropic",
    api_key="local-secret",  # 对应 config.yaml 的 local_api_key；未配置时可以填任意字符串。
)

message = client.messages.create(
    model="gpt-5.5",
    max_tokens=1024,
    system="保持简洁",
    messages=[{"role": "user", "content": "你好，介绍一下你自己"}],
)

print(message.content[0].text)
```

Anthropic 流式：

```python
with client.messages.stream(
    model="gpt-5.5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "写一个 Python 快排"}],
) as stream:
    for text in stream.text_stream:
        print(text, end="")
```

`/anthropic/messages` 和 `/anthropic/v1/messages` 会把 Anthropic `tools` 转成 Responses function tools，把 `tool_choice` 转成
Responses tool choice。模型返回 function call 时，非流式响应会输出 `tool_use` content block；
流式响应会输出 `content_block_start`、`input_json_delta` 和 `content_block_stop`。

有些网关会在 provider base URL 后硬拼 `/v1/models` 做连接测试；请把 base URL 填成
`http://127.0.0.1:1219/anthropic`，不要填到 `/anthropic/messages`。它会命中
`/anthropic/v1/models`。该接口返回 Anthropic-native 模型列表格式；为了通过 Claude-3p
对模型名的 Anthropic family 过滤，模型 id 和 `display_name` 都会使用不含 `gpt`、`codex`
或 `openai` 的 `claude-sonnet-...` 发现别名，例如 `claude-sonnet-5-5`，并带上
`anthropic_family_tier="sonnet"`。请求 `/anthropic/messages` 时，这个发现别名、旧版
`claude-gpt-...` 别名以及裸 `sonnet` tier 都会自动映射回真实 Codex 模型名。
Claude-3p 网关推理会把 base URL 拼成 `/anthropic/v1/messages`，该路径也会走同一套映射。

图片输入支持 Anthropic `image` content block：

- `source.type = "base64"` 会转成 `data:<media_type>;base64,...` 的 `input_image`
- `source.type = "url"` 会转成 URL 形式的 `input_image`

## 用量日志

当 Codex backend 返回真实 usage 时，服务会追加写入：

```text
.codex-usage/usage.jsonl
```

日志只包含 token 统计和运行元数据，不记录 prompt、completion、OAuth token、API key、Authorization header 或完整请求/响应正文。

控制台请求日志会持久化到：

```text
./logs/requests.jsonl
```

该日志同样只记录请求元数据，不记录 prompt 或响应正文。

绑定写入失败时，服务保留已生成的回复，不重复执行上游请求。账号库下独立的 `binding_failures.sqlite3` 保存输出标识摘要、内部账号键、失败时间、错误分类和本地日志关联，不保存原始标识、密文、异常原文或对话。失败证据只用于排查，不参与账号选择。同一标识保留最近一次失败，从失败时起 **15 天**内可跨重启回查。到期立即停止匹配，启动时及每小时清理。相同标识写入成功或删除账号时清除对应证据。正常绑定仍保留 30 天，请求日志保留策略不变。

诊断库暂时不可写时，内存最多暂存 2,048 个输出索引和 2,048 条回查关联，后台每分钟及正常退出时尝试补存。补存前若进程意外退出，或退出时仍无法写入，内存中的证据无法恢复。

收到有效的额度响应头后，服务会立即更新账号主额度，保留原有后台刷新。请求日志按 **5h / 周** 展示收到响应头时的剩余比例和本次估算消耗。点击记录可查看采样时间、重置时间、较上次快照下降的百分点和估算样本数。缺少快照的旧请求也可以按 Tokens 估算，未取得的余量和无法估算的值显示为“—”。

请求统计优先按请求快照中的重置时间划分周期，同一账号同一窗口内相差不超过 60 秒的重置点合并。缺少该窗口快照的记录按时间归入已知周期，无法确定账号或周期的记录跳过。同一请求可分别计入 5h 和 Weekly。每轮的「本服务估算」仅合计有估值的成功请求，覆盖数显示估算范围。「账号观测降幅」取该轮首末有效余量读数的差值，可能包含其他客户端消耗，也可能只覆盖周期的一部分。

上游在生成完成前提供快照。服务将前一次请求的 Tokens 与下一次响应头观测到的降幅配对，按账号、模型和服务档位分别校准。只用同一轮内间隔不超过 60 分钟的连续串行请求，跳过并发、断链、重置或余量回升的区间。由于上游读数取整，零降幅区间也计入样本。

至少 3 个有效区间且累计下降至少 1 个百分点时，分别拟合普通输入、缓存输入和输出的非负系数。双窗口优先用 5h 的变化确定三项的相对比例，再用各自窗口的样本总降幅换算为百分点。分项无法区分时按总 Tokens 比例估算。本轮样本不足时仅借用之前同类周期的系数。仍无法校准时保留日志原估值。

当短空档（从上次完成到下次开始不超过 5 分钟）有至少 10 个有效样本，累计下降至少 3 个百分点时，服务用这些样本预测较长空档的总降幅。如果实际降幅既超过预测的 2 倍，又比预测多 2 个百分点以上，较长空档按 `√(300 / 空闲秒数)` 降权，减少其他客户端用量对单价的影响。

每个账号的 5h 和 Weekly 分别按重置周期约束。快照采样前已完成请求的累计估算不得超过 `100% − 快照剩余比例 + 1 个百分点`，其中 1 个百分点用于容纳读数取整。不同模型共享上限，超出时按原估算比例分段下调。最后一张快照后完成的请求仍计入，整轮最多 100%。快照只限制过高的估算，账号的其他消耗不会自动分给本服务。

随样本更新，日志和统计会重算已归入该周期的成功请求，原始文件保持不变。接口 `/admin/requests` 的 `estimates` 按请求 ID 和窗口分钟数提供重算值，优先于原始 `quota.windows` 中的旧估值。只要返回了 `estimates` 就替换已加载范围的估值表，后台快照变化也会触发更新。日志和周期摘要用 `estimate_pp` 表示最终估算，发生下调时用 `unconstrained_pp` 保留快照约束前的值。估算仅供参考，不影响调度或 Tokens 统计。

## 测试

```bash
python -m pytest -v
```
