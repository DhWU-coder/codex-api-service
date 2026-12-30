# codex-api-service

[中文 README](README.md)

This project wraps a local Codex OAuth session as an OpenAI-compatible API service.
By default, it listens on:

```text
http://127.0.0.1:1219/v1
```

Supported endpoints and features:

- `GET /v1/models`
- `POST /v1/chat/completions`
- `POST /v1/responses`
- `POST /anthropic/messages`
- `POST /anthropic/v1/messages`
- `GET /anthropic/v1/models`
- `GET /ui` local console
- `GET /admin/health` console runtime status
- `GET /admin/models` console model catalog
- `GET /admin/oauth/accounts/{account_key}/activation-history` account activation history
- `POST /admin/oauth/accounts/{account_key}/refresh` manual quota refresh for one account
- Non-streaming responses and `stream: true` SSE streaming
- Successful requests can be written to `.codex-usage/usage.jsonl`

## Install

```bash
source .venv/bin/activate
pip install -e ".[dev]"
```

## Codex OAuth

The service stores accounts separately under the project's `.codex-oauth/` directory. It automatically imports an existing Codex OAuth file from the default location:

```text
~/.codex/auth.json
```

Each account's `auth.json` remains persistent, so a normal service stop or restart does not require another login. Usage refreshes reuse one Codex app-server per account and set `CODEX_SQLITE_HOME` to a service-owned temporary directory for SQLite-backed logs, goals, and memories. Shutdown removes only that temporary runtime state; account credentials, the registry, and response bindings remain intact.

You can complete Codex login first:

```bash
codex
```

Accounts with missing credentials or authentication failures are marked as requiring login and
excluded from rotation without changing their enabled setting. Sign in again from the console
to restore them with new, unexpired credentials; requests never start an interactive login flow.
Ordinary requests can try another account before any streaming event has been sent.
If no accounts are available, the service returns 503 with code `oauth_accounts_unavailable`
(an error event for an already-started SSE stream). Temporary quota-read failures do not invalidate
authentication, and stale quota results, restarts, or re-importing rejected credentials do not
restore an invalid account. Rejection records contain token fingerprints only, not raw tokens.

For `/v1/responses`, the service uses `previous_response_id`, a replayed reasoning item ID
(`rs_…`), or a hash of its `encrypted_content` to select the original OAuth account.
Streaming and non-streaming responses register bindings on completion. The local binding
database keeps hashes, internal keys and expiry times for 30 days across restarts. Send
the full context with each request. The service uses `previous_response_id` only for local routing.

If the bound account runs out of its 5-hour or weekly quota before any output, the service
uses weighted routing to select another enabled account that supports the same model.
The new account receives the visible conversation, instructions and paired function or
custom tool calls and results. The service drops prior encrypted reasoning items, keeps
the model and reasoning settings, and updates the binding only after a completed response.
Temporary rate limits, authentication failures and disabled accounts do not trigger this transfer.

If all supplied bindings are missing or expired, the service can rebuild the conversation
from visible history. Include a user message followed by an assistant reply or a complete
tool exchange. The service removes old reasoning items before selecting an account.
After completion, old identifiers only locate the continuation route. They never establish
ownership of an earlier reasoning item.

Missing history, unpaired tools, encrypted compaction, account-specific file references,
conflicting histories and an unresolved previous response alongside a known reasoning
binding prevent automatic continuation. A 409 error
explains the issue. If no account has quota, wait for a reset. Streams report errors via SSE.
Search for **换号** in the request log to see the accounts and the reason for a successful
switch. The completing account receives the request and token counts.

Search for **自动重建** to find completed rebuilds. Open **绑定诊断** in a new Responses
log entry to inspect matches, expiry evidence, blocked rebuilds, reasoning output and
write results. IDs and encrypted content count as separate indexes. A failed write
preserves the completed response. Search for **写入失败** and select **查看原请求日志**
to inspect the original request while its account and log entry remain visible.

The separate `binding_failures.sqlite3` database in the account directory retains output
hashes, account keys, failure times, error categories and local log links for **15 days**
across restarts. Reading a record does not extend retention. Expired evidence stops
matching immediately and is purged on startup and hourly. Successful writes and account
deletion clear the corresponding evidence. Normal bindings keep their 30-day lifetime.
If the diagnostic database is unavailable, the service holds up to 2,048 indexes and
2,048 links in memory and retries every minute and on shutdown. Unsaved evidence is
lost on exit. Missing records without evidence are marked **证据不足**.

## Configuration

The public repository only includes `config_example.yaml`. Copy it to `config.yaml` for local use.
`config.yaml` is ignored by Git by default, so local keys, paths, and personal settings are not committed.

```bash
cp config_example.yaml config.yaml
```

If `config.yaml` is missing, the service uses built-in defaults.

Common fields:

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
```

Use the account dispatch setting on the Configuration page to switch between single-account and multi-account routing. The OAuth Accounts page shares the same enabled state, and the Account Concurrency Load page refreshes active requests and queued tasks every second.

Disabled accounts stay disabled through sign-in, credential sync, page refresh and restart. They receive no requests and have zero weight and estimated share. Automatic quota checks follow the same schedule as for enabled accounts. Select **刷新额度** on a disabled account’s card for an immediate check. Select the account name and expand **启停记录** to view timestamps, state changes, sources and direct client IPs. The registry keeps the latest 500 changes across all accounts and removes an account’s entries on deletion.

Management clients should include the account snapshot’s `dispatchRevision` in activation PATCH and dispatch PUT requests. On a 409 conflict, reload the accounts and review the selection. Legacy activation PATCH and dispatch PUT requests without a revision cannot reactivate disabled accounts.

You can also set the local API key with an environment variable:

```bash
export CODEX_API_SERVICE_KEY=local-secret
```

## Start Locally

Run this from the project directory:

```bash
source .venv/bin/activate
python -m codex_api_service.app
```

When you see `Uvicorn running on http://127.0.0.1:1219`, the service is running.
This mode keeps the current terminal occupied; closing the terminal stops the service.

The startup output also prints copyable URLs. If `server.host` is `0.0.0.0`, it also prints the actual external access URLs:

```text
Codex API Service starting
  Server:      http://127.0.0.1:1219
  Local API:   http://127.0.0.1:1219/v1
  Local UI:    http://127.0.0.1:1219/ui
  Health:      http://127.0.0.1:1219/health
```

Check the service from another terminal:

```bash
curl http://127.0.0.1:1219/health
curl http://127.0.0.1:1219/v1/models
curl http://127.0.0.1:1219/admin/models
```

Print the effective configuration without secrets:

```bash
codex-api-service --print-config
```

## Background Service Management

`codex-api-service` automatically uses the current platform's per-user background service: launchd on macOS, a systemd user service on Ubuntu/Linux, and a per-user scheduled task on Windows. No platform-specific installation script is required.

Start the background service; `start` and `run` are equivalent:

```bash
codex-api-service start
codex-api-service run
```

Stop the background process while preserving its registration and login auto-start configuration; `stop` and `end` are equivalent:

```bash
codex-api-service stop
codex-api-service end
```

Restart a registered background service:

```bash
codex-api-service restart
```

Stop the service and remove its system registration:

```bash
codex-api-service uninstall
```

Running `codex-api-service` without arguments only prints help. The internal background runner prefers the project `.venv`; if the virtual environment is missing, it prints a `WARNING` and falls back to global Python.

`start`, `run`, and `restart` print URLs from the effective configuration. When `server.host` is `0.0.0.0`, the output also includes copyable `External API` and `External Console` URLs. These URLs indicate access through the LAN or current network interface; they do not automatically provide public internet routing or HTTPS. Configure `api.local_api_key` before exposing the service externally.

Background log locations:

- macOS: `./logs/launchd.out.log` and `./logs/launchd.err.log`
- Windows: `.\logs\windows.out.log` and `.\logs\windows.err.log`
- Ubuntu/Linux: the systemd user journal

## Local Console

After the service starts, open:

```text
http://127.0.0.1:1219/ui
```

The console includes three pages:

- Chat: stream chat directly through `/v1/chat/completions`.
- Request logs: inspect recent endpoints, models, status codes, latency, and token usage, with filtering and expandable details.
- The account menus show signed-in accounts, including rate-limited and manually disabled accounts. The plan and last six characters of each account key distinguish identical names. Signing in again restores hidden history. Use **全部账号** to see records without an account key.
- **Deleting an OAuth account permanently removes its request and usage logs from this project.** Older usage entries require a unique matching request ID. Ambiguous entries are preserved. Wait for active requests to finish before deleting an account. Automatic CLI sync skips deleted accounts. To add one again, select **同步当前登录** or sign in manually.
- Open **请求统计** beside the request log title to chart tokens, quota usage, and requests by account. Each bar covers one 5-hour (when available) or weekly reset cycle. The charts use the full log history and keep each cycle intact when filtering by date.
- The service estimates quota use from uncached input, cached input, and output tokens. It calibrates each account, model, and service tier using consecutive, non-overlapping requests up to an hour apart. Each window needs at least three intervals and a total drop of one percentage point. When samples are scarce, it can reuse coefficients from earlier cycles without carrying over their usage. Intervals with over five minutes of idle time receive less weight when enough short intervals indicate an unusually large drop.
- Each snapshot limits estimated consumption for already completed requests to the account's used percentage plus one percentage point for rounding. Estimates across models share the same budget. Calls completed after the last snapshot still count, up to 100% per cycle. Adjustments are proportional within each affected interval. The UI shows the estimate before adjustment alongside the updated figure. Estimates do not affect routing or token counts.
- The log checks for new requests every 10 seconds and statistics refresh every 30 seconds. Updates pause when the view is hidden and resume immediately when you return. A failed refresh keeps the last successful result and timestamp visible.
- Configuration: edit the default model, usage logging, authentication paths, and API key.
- Model configuration: set the default reasoning effort and fast mode for every real model in the dynamic Codex CLI catalog.
- Status strip: show OAuth, Fast, usage logging, and Codex CLI version status.

The chat page supports Markdown fenced code blocks and per-block copy actions.

The public repository does not commit `codex_api_service/static/ui/` build output.
After the first clone, or after editing `frontend/`, rebuild the console:

```bash
npm --prefix frontend install
npm --prefix frontend run build
```

## OpenAI SDK Example

When callers omit explicit request options, the service uses the real model's entry in `codex.model_request_defaults`.
Unconfigured models use `reasoning_effort="medium"` with fast mode disabled. Requests can override model defaults with
`reasoning_effort`, `reasoning.effort`, `fast_mode`, or `service_tier`.
The service maps fast mode to the Codex OAuth backend value `service_tier="priority"`.

The compatibility layer accepts common OpenAI SDK parameters, including `temperature`, `top_p`, `max_tokens`, `max_output_tokens`, `response_format`, `stop`, `seed`, and penalty parameters.
The current Codex OAuth backend does not support these sampling or format options, so the service ignores them locally to avoid upstream `Unsupported parameter` errors.

`/v1/chat/completions` accepts images in a user message's `content` array, without a separate image endpoint:
`{"type":"image_url","image_url":{"url":"https://example.com/image.png","detail":"high"}}`.
The URL can be an image URL or a Base64 data URL such as `data:image/png;base64,...`.
Text and images retain their order; multiple images and image-only messages work in both streaming and non-streaming requests.
The proxy converts images to Responses `input_image` blocks and preserves the URL and explicit `detail`.
Allowed detail values are `auto`, `low`, `high`, and `original` (model support varies); omitted values use the upstream default.
Malformed image parameters return HTTP 400 (`invalid_request_error` / `invalid_image`) before calling upstream, instead of silently dropping the image.
The upstream validates image contents and URL accessibility; the proxy does not download or decode images.

Both `/v1/chat/completions` and `/v1/responses` support function tools, `tool_choice`
(`auto`, `required`, `none`, or a specific function), and boolean `parallel_tool_calls`.
Responses accepts native flattened function definitions as well as Chat's nested `function` format.
Chat returns `message.tool_calls` or streaming `delta.tool_calls` with `finish_reason="tool_calls"`.
Responses preserves function calls, reasoning items, and messages in `output`; a tool-only response
has empty `output_text`, so inspect `response.output` for `call_id`, `name`, and `arguments`.
Streaming Responses forwards `response.output_item.*` and `response.function_call_arguments.*` events.
The caller executes the function and submits a `function_call_output` with the matching `call_id`
in the next request's `input`. When replaying history manually, retain the previous function calls
and reasoning items as well.

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:1219/v1",
    api_key="local-secret",  # Any string works when local_api_key is not configured.
)

response = client.chat.completions.create(
    model="gpt-5.5",
    messages=[{"role": "user", "content": "Hello, introduce yourself"}],
    extra_body={"fast_mode": False},  # Explicit values win; omit this to use the model default.
)

print(response.choices[0].message.content)
```

Streaming:

```python
stream = client.chat.completions.create(
    model="gpt-5.5",
    messages=[{"role": "user", "content": "Write a Python quicksort"}],
    stream=True,
    stream_options={"include_usage": True},
)

for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="")
```

Responses API:

```python
response = client.responses.create(
    model="gpt-5.5",
    input="Explain this local Codex OAuth proxy service in three sentences",
)

print(response.output_text)
```

Anthropic Messages API:

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="http://127.0.0.1:1219/anthropic",
    api_key="local-secret",  # Matches config.yaml local_api_key; any string works if unset.
)

message = client.messages.create(
    model="gpt-5.5",
    max_tokens=1024,
    system="Keep it concise",
    messages=[{"role": "user", "content": "Hello, introduce yourself"}],
)

print(message.content[0].text)
```

Anthropic streaming:

```python
with client.messages.stream(
    model="gpt-5.5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Write a Python quicksort"}],
) as stream:
    for text in stream.text_stream:
        print(text, end="")
```

`/anthropic/messages` and `/anthropic/v1/messages` map Anthropic `tools` to
Responses function tools and map `tool_choice` to Responses tool choice. When
the model returns a function call, non-streaming responses include an Anthropic
`tool_use` content block; streaming responses emit `content_block_start`,
`input_json_delta`, and `content_block_stop`.

Some gateways append `/v1/models` to the provider base URL during connection
tests. Use `http://127.0.0.1:1219/anthropic` as the base URL so discovery reaches
`/anthropic/v1/models`; do not set the base URL to `/anthropic/messages`. This
endpoint returns the Anthropic-native model list shape. To pass Claude-3p's
Anthropic-family model-name filter, model IDs and `display_name` use a
`claude-sonnet-...` discovery alias that does not contain `gpt`, `codex`, or
`openai`, such as `claude-sonnet-5-5`, and include
`anthropic_family_tier="sonnet"`. Requests to `/anthropic/messages` map that
discovery alias, old `claude-gpt-...` aliases, and the bare `sonnet` tier back
to the real Codex model name automatically.
Claude-3p gateway inference appends `/v1/messages` to the base URL, so
`/anthropic/v1/messages` uses the same mapping.

Image input supports Anthropic `image` content blocks:

- `source.type = "base64"` becomes a `data:<media_type>;base64,...` `input_image`
- `source.type = "url"` becomes a URL `input_image`

## Usage Logs

When the Codex backend returns real usage data, the service appends it to:

```text
.codex-usage/usage.jsonl
```

The log only stores token statistics and runtime metadata.
It does not record prompts, completions, OAuth tokens, API keys, Authorization headers, or full request and response bodies.

Console request logs are persisted to:

```text
./logs/requests.jsonl
```

This log also stores request metadata only, without prompts or response bodies.

## Tests

```bash
python -m pytest -v
```
