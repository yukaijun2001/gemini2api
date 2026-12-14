# 智能体长对话与主动压缩

使用网关签发的业务访问密钥。Base URL 填到 `/v1` 为止，例如 `https://gateway.example.com/v1`，不要重复拼接 `/v1`。模型名以 `GET /v1/models` 为准。不同用户应使用不同访问密钥。

| 客户端 | 协议 | 多轮方式 |
| --- | --- | --- |
| DeepSeek Harness 等 OpenAI 兼容客户端 | `POST /v1/chat/completions` | 每轮发送完整 `messages`，或固定 `conversation_id` 只发新一轮。流式客户端可请求 `stream_options.include_usage=true`。 |
| Codex CLI | `POST /v1/responses`，HTTP SSE | 默认由客户端维护历史。自有客户端可用 `previous_response_id` 携带上轮 ID，只发新输入或工具结果。 |
| Anthropic 兼容智能体 | `POST /v1/messages` | 每轮发送完整 `messages`，支持 `tool_use` 和 `tool_result`。 |

## 让客户端先压缩

Codex CLI 0.177.3 支持独立命名配置。将 [示例](../../examples/gemini-gateway.config.toml) 另存为 `${CODEX_HOME:-$HOME/.codex}/gemini-gateway.config.toml`，不要覆盖已有的 `config.toml`。在示例里修改 `base_url` 和 `model`，通过环境变量 `GEMINI2API_API_KEY` 提供访问密钥，然后启动：

```sh
codex --profile gemini-gateway
```

`model_context_window = 48000` 是提供给客户端的规划值，不是上游容量承诺。`model_auto_compact_token_limit = 24000` 让 Codex 在需要继续工作时主动整理历史。自定义提供商可能会走普通 `/responses` 请求生成摘要，并在下一轮回传摘要，而不是调用独立的 `/responses/compact`。客户端整理可能多一次模型调用。

若使用本文的浏览器后端，建议在 DeepSeek Harness 或 Codex 的独立配置中先按 **6,000 估算 token** 主动压缩历史（Codex 将示例中的 `model_auto_compact_token_limit` 改为 `6000`）。这是给以英文、代码为主的输入预留约 8,000 字符给工具等额外内容的起点；不同语言的换算和客户端计数不同。首轮就带有过多固定指令或工具时，提前压缩历史也不能解决。网关不会修改客户端的本地配置、对话列表或界面计数。

### 首轮就提示 `CONTEXT_WINDOW_EXCEEDED`

新会话也可能携带工作区文本和几百个工具定义。思考等级不改变这些输入。先在客户端停用本次无关的插件或 MCP 服务，用空白工作区测试同一个问题。只做普通问答的 API 请求可以不传 `tools` 或使用 `tool_choice: "none"`。

**浏览器输入预算是 32,000 个字符，不是 32,000 个 token。** 这是根据部署时网页编辑器回读结果采用的保守值，不代表所有模型的上下文窗口。Worker 接口能接收 200,000 字符，并不代表网页会保留这些字符。纯文本请求会在发送前合计系统指令、历史、最新消息和工具说明的长度。

网关开启自动压缩时，会尝试共享重复的参数结构。如果完整目录仍超出输入预算，且工具名唯一，会改发包含所有工具名和简短用途的索引（`X-Context-Tool-Mode: indexed`）。普通文本可直接回答。若需调用工具，网关仅加载选中工具的参数定义，再请求一次模型生成参数。第一轮猜测的参数不会传给客户端，工具仍由客户端执行。明确指定单个函数时可直接使用该函数的定义。选择范围过大、同名冲突或当前输入本身过大时仍可能返回错误。

`X-Context-Max-Chars` 给出该请求的字符规划上限。超限时，`messages` 是渲染后的消息长度，`system/developer`、`latest user` 是其中两项的估算长度；`tool prefix` 包含工具声明和调用格式。若 `system/developer` 本身过大，请精简工作区指令和自动注入的参考文件；若是 `latest user`，拆分粘贴的长文本或大文件。错误诊断只记录数量，不包含提示词和工具内容。

## 网关兜底

管理面板 → **设置 → 性能 → Agent 上下文自动压缩阈值**。默认 `32000`，可填 `1024`–`50000` 或 `0` 关闭，保存后即时生效。计数是最终提示词的 UTF-8 字节数除以 4 向上取整，包括工具和指令，不是提供商的精确分词。独立转发的第三方模型不经过这层改写。

- 超过 token 阈值或浏览器字符预算时，网关优先保留系统/开发者指令、当前问题、最近记录、媒体和待处理的工具调用。已完成的调用及其结果按组折叠。大工具目录先移除 JSON 冗余空白，必要时缩短说明文字，保留工具名、参数结构、枚举、约束和必填字段。
- 旧轮次使用本地摘录，优先保留初始任务、与当前问题相关的标识符和最近决策。不额外请求上游，也不把摘录当指令。**摘录会丢失细节**；需精确逐字引用时请重传原文。当前任务本身过大等不可压缩情况不会被强行裁剪；若第一次生成的输入仍超出预算，在开启 SSE 和占用槽位前返回 422，不计入账号失败次数。
- Chat / Responses 可传 `context_management: [{"type":"compaction","compact_threshold":16000}]` 提前触发，或 `truncation: "disabled"` 禁止自动压缩。面板设为 0 时禁止自动压缩，显式请求 `/responses/compact` 仍可用。
- `X-Context-Compacted` 表示网关是否改写本次输入，`X-Context-Folded-Items` 是折叠的历史条目数；`X-Context-Estimated-Tokens` 与 `X-Context-Effective-Tokens` 分别给出压缩前后估算，`X-Context-Compact-Threshold` 是本次阈值。客户端自己已压缩的请求，这里的 `Compacted` 可能仍是 `false`。

## 多轮与工具

Chat 完整历史以客户端为准，不重复追加。同一 `conversation_id` 只传一条新用户消息或一批工具结果时，会尝试恢复缓存。`user` 或 `safety_identifier` 是额外的命名空间，不能替代独立访问密钥。流式第一轮就要提供稳定、唯一的 `conversation_id`。同一对话按顺序提交，不要并发写入。

浏览器后端在历史快照中记录实际回答的槽位。相同作用域下的 Chat `conversation_id`、Responses `previous_response_id` 以及同一次工具索引的两个阶段使用同一槽位，避免下一轮切到不同账号。每次调用仍检查当前访问范围；不把已有网页标签当作历史来源，也不把槽位 ID 加入提示词或回复。没有关联 ID 的独立请求不保证落在同一槽位。

Responses 第二轮可用下面的请求，`previous_response_id` 是上一轮的 `id`，工具调用结果使用上一轮的 `call_id`，不是输出项 `id`。第二轮重新传入需要的 `instructions` 和 `tools`；如果已传完整历史，不要再带 `previous_response_id`。

```json
{
  "model": "gemini-4-neon",
  "previous_response_id": "resp_...",
  "input": [{"type":"function_call_output", "call_id":"call_...", "output":"42"}],
  "stream": true
}
```

历史快照按访问密钥、模型、用户和会话标识隔离。缓存限本进程，保留 1 小时，最多 256 条、合计 32 MiB，单快照 2 MiB / 2,048 个条目。超限时优先存压缩后的快照；内存淘汰、服务重启或请求落到其他进程后，应重传历史。Responses 的 `store: false` 不保存本轮快照，不可用本轮 ID 继续。未知 ID 返回 400。该开关不控制独立的网关日志或上游留存策略。

`POST /v1/responses/input_tokens` 返回输入规模估算，`POST /v1/responses/compact` 返回 `response.compaction` 和可重传的 `output` 数组。两个端点都接收 `model` 与 `input`，都不调用生成模型。这里的压缩结果是可读摘录和原始条目，不是 OpenAI 的加密 compaction item，不接受外部不透明引用。

## 如何看长等待和 502

浏览器生成共用一次请求的时间预算（`BROWSER_WORKER_TIMEOUT`，默认 120 秒）。排队、打开页面、故障切换、工具索引与参数生成都从同一预算扣除；心跳不会重置计时。网关外的 SDK 自动重试属于新请求，排障时可暂时关闭，避免把多次请求的耗时算成一次。

- 页面崩溃时，worker 回收出错的页面和运行上下文，保留持久化目录，下次请求再打开。网关不会把这次输入自动发遍其他槽位，也不会把崩溃当成账号过期。
- 浏览器 worker 接到生成请求后，排队、准备对话和确认选项共用 20 秒，且不超过本次请求的剩余预算。日志 `browser preparation stage=... elapsed_ms=... code=...` 区分 `queue`、`conversation`、`thinking`、`model`、`composer`；不包含输入内容。该阶段不包括网关上游的账号池排队及冷启动开页。
- 浏览器后端的 Chat Completions 在准备阶段暂缓发送角色帧。网页明确禁用所选模型或思考等级时，不提交消息、不改成 Auto，也不能据此推断订阅等级。响应头尚未发出时，即使 `stream: true` 也会收到 HTTP 422 JSON，`error.code` 为 `model_unavailable` 或 `thinking_level_unavailable`，`error.param` 指明对应参数。`context_length_exceeded` 则是输入超限，原因不同。
- 面板的模型列表是网关目录，不是某个页面此刻的可用性承诺。切换对话时只检查可见的连接提示，不把聊天里的“重新加载”等文字当作网络故障。菜单加载中或重绘时会短暂等候，计入原有准备预算；仍被禁用的选项不会被点击。确认网页准备失败会返回 `504 browser_not_ready`，不同于提交后的生成超时。
- 模型测试页只在明确未提交的上述两种选项错误或 `browser_not_ready` 下恢复原草稿，不覆盖已经编辑的内容和新对话。刷新目录不会擅自替换所选模型。若模型确实不可用，请检查服务端网页的可用选项，或手动选择另一个可用模型；不会自动改用其它模型、账号或重发。
- 收到 worker 就绪信号或首个内容后按 SSE 发送。冷启动、旧 worker 等迟迟未确认时，网关最多暂扣前 25 秒内的心跳，之后到达的心跳会开启流。若已开启 SSE，后续错误仍用流内错误事件。Chat 和 Responses 直连路径不会把空白、仅思考或空工具文本当成成功的正文；有效工具调用和生成图片除外。
- 非流式超时返回 `504 timeout_error`。SSE 建立后 HTTP 状态仍可能是 `200`，要检查流内的 `error` 或 `response.failed`，不能只看 `[DONE]`。在实时日志里可搜索 `stream_error` 或 `stream_incomplete`；`worker_attempts:N` 表示网关实际发起的生成次数，不含排队和开页。
- Chat 准备期间若明确收到客户端断开事件且尚未发出响应头，内部日志记为 `499`。这表示连接已断开，不表示用户一定手动取消，也不表示模型不可用。此时不自动重发。
- 请求携带工具时，需要先拿到完整结果以检查工具调用参数。角色帧和心跳都不是模型正文，`ttft_ms` 为空表示尚未发出内容帧。超长输入会在提交前校验；不匹配时停止，不把整段文本再追加一次。

## 离线验收

```sh
.venv/bin/python -m pytest -q tests/unit/test_agent_context.py tests/unit/test_agent_tool_budget.py
.venv/bin/python -m pytest -q tests/unit/test_chat_admission.py tests/unit/test_worker_preparation.py tests/unit/test_responses_visible_output.py
.venv/bin/python scripts/smoke_codex_agent.py --try-compact
```

最后一条使用已安装的 Codex CLI、临时配置和仅限回环的模拟模型。测试把客户端阈值降到 4,096，检查工具往返、客户端压缩请求及摘要复用。它不评估真实模型的答案质量或耗时。
