# MyAgent — 三层架构循环决策链 Agent 后端

基于**领域层 / 应用层 / 适配层**三层整洁架构（依赖反转，零 LangChain 依赖）搭建的 Agent 后端项目骨架。

## 运行流程

```text
用户输入 + session_id
   │
   ▼
[SessionStore] 加载历史会话 -> 记录本轮快照 -> 追加 User 消息并落盘
   │
   ▼
┌────────────── 循环决策链（受 max_cycles 上限保护） ──────────────┐
│  1. 组装 AgentContext（指令 + 历史消息 + 可用工具）               │
│  2. ModelClient.generate(context) -> 文本回复 或 ToolCalls       │
│  3. 立即保存 Assistant 消息到 SessionStore                       │
│  4. 若无 ToolCalls -> 返回最终回复，本轮结束                      │
│  5. 若有 ToolCalls -> 逐个执行：                                 │
│       LoopGuard 防死循环检查 -> ToolReviewer 审核                │
│         ├─ 审核通过 -> 执行工具 -> 写入 ToolResult 消息并落盘    │
│         └─ 审核拒绝 -> 不执行   -> 写入拒绝原因消息并落盘        │
│     交回模型继续下一轮决策                                       │
└──────────────────────────────────────────────────────────────────┘
   │
   ▼（达到 max_cycles 或模型给出最终回复）
持续持久化完成，下次传入相同 session_id 即可接着聊（或按 snapshot_id 回滚）
```

## 三层目录结构

| 层 | 目录 | 职责 |
| --- | --- | --- |
| **领域层** | `app/domain/` | 零外部依赖。定义 `Session`（含快照回滚与滚动摘要 `ContextSummary`）、`MemoryEntry` / `MemoryScope`、`AgentContext`（含记忆/摘要拼装与旧工具输出折叠）、`Tool` / `ToolSpec` / `ReviewDecision`、`Message` / `ToolCall` / `ToolResult` 以及 `LoopGuard` 防震荡规则。 |
| **应用层** | `app/application/` | 定义 `ModelClient`、`SessionStore`、`MemoryStore`、`ContextCompressor`、`ToolReviewer` 端口协议（`ports.py`），由 `AgentService` 编排记忆加载、上下文压缩、模型调用、工具审核、持续保存与循环控制。 |
| **适配层** | `app/adapters/` | 对接外部实现：`llm/`（OpenAI 兼容多模型 Function Calling + 离线 Mock）、`storage/`（按用户/日期分层的本地 JSON 会话与 Markdown 记忆 / 内存 / MongoDB）、`context/`（LLM 与离线规则滚动摘要）、`tools/`（示例工具 + `remember`/`search_memory` + Tavily 搜索）、`review/`（规则与人工审批）、`cli/` 与本地 `web/` 入口。 |

```text
Myagent/
├── main.py                              # CLI 启动入口
├── app/
│   ├── bootstrap.py                     # CLI 和 Web 共用的服务装配
│   ├── config.py                        # 分组配置（多模型 / Mongo / Redis / Milvus / 工具）
│   ├── domain/
│   │   ├── message.py                   # Role, Message, ToolCall, ToolResult, ModelResponse
│   │   ├── tool.py                      # Tool, ToolSpec, ToolRiskLevel, ReviewDecision
│   │   ├── session.py                   # Session, SessionSnapshot（快照回滚）
│   │   ├── context.py                   # AgentContext（指令 + 历史窗口 + 工具列表）
│   │   └── guard.py                     # LoopGuard（重复调用与 A-B-A-B 震荡检测）
│   ├── application/
│   │   ├── ports.py                     # ModelClient, SessionStore, ToolReviewer 端口接口
│   │   └── agent_service.py             # AgentService 核心编排服务
│   └── adapters/
│       ├── llm/                         # openai_client.py, mock_client.py
│       ├── storage/                     # file_store.py, memory_store.py, mongo_store.py
│       ├── tools/                       # builtin.py（QueryOrder / DeleteOrder / TavilySearch）
│       ├── review/                      # policy_reviewer.py（策略与人工确认审核）
│       ├── cli/                         # runner.py（单轮/交互/续聊/回滚命令行入口）
│       └── web/                         # 本地会话 API 和聊天界面
└── tests/
    └── test_agent_service.py            # 核心编排、审核拒绝回传、持续保存续聊、回滚与守卫测试
```

## 快速开始

在项目目录启动基于 **FastAPI + Uvicorn** 的本地工作台，然后打开 [MyAgent](http://127.0.0.1:8000/)（交互式接口文档：[Swagger UI](http://127.0.0.1:8000/docs)）。

```powershell
py -m app.adapters.web --offline
# 或使用 uvicorn 工厂模式启动（支持 --reload）
uvicorn app.adapters.web.server:create_default_app --factory --reload --port 8000
```

输入框下方可以按厂商选择模型。模型菜单支持新增和删除自定义模型，模型列表由后端提供，浏览器记住当前选择。Web 与 CLI 默认按用户和日期落盘到本地 `.data/<user>/`：
- 会话历史（含快照与滚动摘要）：`.data/<user>/sessions/YYYY/MM/DD/<session_id>.json`（兼容读取旧 `.data/sessions/*.json`）
- 长期记忆：`.data/<user>/memory/MEMORY.md`（长期偏好）与 `.data/<user>/memory/YYYY/MM/DD.md`（每日记录）

可通过 `--user <用户名>`（或 `.env` 中的 `DEFAULT_USER_ID`）切换本地用户目录。使用已配置的模型时，去掉 `--offline` 后启动，再在输入框下方选择厂商和模型。`--provider deepseek` 等启动参数可指定默认提供方。

### 命令行

```powershell
# 1. 脱敏检查 .env 配置状态
py main.py --check-config

# 2. 离线体验「提出高危工具 -> 审核拒绝 -> 改用安全工具 -> 最终回复」完整闭环
py main.py --offline --session demo_01 "帮我处理异常订单 ORD-1001"

# 3. 用相同 session_id 接着聊（历史消息已持续保存在 .data/sessions/demo_01.json）
py main.py --offline --session demo_01 "那帮我总结一下刚才的结果"

# 4. 查看所有已保存会话 / 回滚到某个快照
py main.py --list-sessions
py main.py --session demo_01 --rollback cp_002

# 5. 调用真实模型（默认 .env 中的 qwen-flash，或切 --provider deepseek）
py main.py --session live_01 "帮我查一下订单 ORD-1001 的状态"
py main.py --provider deepseek --interactive

# 6. 切换 MongoDB 存储（需安装 pymongo 且本地 Mongo 已启动）
py main.py --storage mongo --session mongo_01 "测试 MongoDB 持久化"

# 7. 运行全部单元测试
py -m unittest discover -s tests -v
```

## 标准 MCP Server 接入（默认推荐 Google 官方 `chrome-devtools-mcp`）

MyAgent 支持在 `.data/<user_id>/mcp_servers.json` 中声明一个或多个标准 MCP Server（支持 `stdio` 本地子进程与 `streamable_http` 远端服务），并在 Web（FastAPI `lifespan`）与 CLI 启动时自动连接、退出时通过 `AsyncExitStack` 安全回收子进程；未安装 `mcp` 依赖、配置文件不存在或单个 Server 连接失败时会自动降级跳过，不影响主服务运行。

### 启用 Google 官方 `chrome-devtools-mcp`（默认浏览器 MCP）

1. 确保本地已安装 Google Chrome、Node.js（支持 `npx`）与 Python `mcp` SDK（`pip install -e .` 或 `pip install "mcp>=1.6.0"`）。
2. 复制根目录示例配置 [mcp_servers.example.json](mcp_servers.example.json) 到 `.data/default/mcp_servers.json`（若使用自定义 `--user <uid>`，则放到 `.data/<uid>/mcp_servers.json`）：

```json
{
  "servers": [
    {
      "name": "chrome_devtools",
      "enabled": true,
      "transport": "stdio",
      "command": "npx",
      "args": ["-y", "chrome-devtools-mcp@latest"],
      "allowed_tools": [
        "list_pages",
        "select_page",
        "new_page",
        "navigate_page",
        "take_snapshot",
        "take_screenshot",
        "click",
        "fill",
        "list_console_messages",
        "list_network_requests",
        "close_page"
      ],
      "blocked_tools": [],
      "default_risk_level": "moderate",
      "tool_risk_overrides": {
        "list_pages": "safe",
        "select_page": "safe",
        "navigate_page": "safe",
        "take_snapshot": "safe",
        "take_screenshot": "safe",
        "list_console_messages": "safe",
        "list_network_requests": "safe",
        "get_network_request": "safe",
        "get_console_message": "safe",
        "new_page": "moderate",
        "close_page": "moderate",
        "click": "moderate",
        "fill": "moderate",
        "press_key": "moderate",
        "hover": "moderate",
        "wait_for": "moderate",
        "evaluate_script": "dangerous",
        "upload_file": "dangerous",
        "handle_dialog": "dangerous"
      },
      "max_output_chars": 8000
    }
  ]
}
```

### 运行模式切换（有头 / 直连当前 Chrome / 无头后台）
- **默认有头模式**（`["-y", "chrome-devtools-mcp@latest"]`）：直接调起可见的独立 Chrome 窗口，方便实时观察操作并随时人工接管登录或扫码。
- **直连已打开的本机 Chrome（`--autoConnect`）**：
  1. 在本机 Chrome 地址栏打开 `chrome://inspect/#remote-debugging`，勾选启用远程调试（Chrome 144+）；
  2. 将配置中 `args` 改为 `["-y", "chrome-devtools-mcp@latest", "--autoConnect"]` 并重启或调用 `POST /api/mcp/reload`，即可复用当前浏览器会话与登录态。
- **后台无头模式（`--headless`）**：将 `args` 改为 `["-y", "chrome-devtools-mcp@latest", "--headless"]`，适合纯自动化抓取。

### 安全治理与观测说明
- **命名空间隔离**：工具统一注册为 `mcp_<server_name>__<tool_name>`（例如 `mcp_chrome_devtools__take_snapshot`），并自动计入 `Customizations` 预算监控的 **`MCP Tools`** 分类（超预算时自动排除并在 `GET /api/customizations/usage` 中显式报告）。
- **白名单控预算**：`chrome-devtools-mcp` 默认暴露 33 个工具，通过 `allowed_tools` 仅开放核心 11 个工具，可显著降低每轮请求的 Token 占用。
- **三档风险分级与 `/btw` 隔离**：
  - `safe`（只读观测）：`list_pages`、`select_page`、`navigate_page`、`take_snapshot`、`take_screenshot`、`list_console_messages`、`list_network_requests` 等；
  - `moderate`（交互操作）：`new_page`、`close_page`、`click`、`fill`、`press_key`、`hover`、`wait_for`；
  - `dangerous`（高危执行）：`evaluate_script`、`upload_file`、`handle_dialog`，会进入 `PolicyToolReviewer` 拦截或人工审批，且在 `/btw` 侧边追问中被物理禁用。
- **输出防撑爆**：单次返回超过 `max_output_chars`（默认 `8000` 字符）会自动截断并附截断提示；图片内容自动转为紧凑占位符。
- **脱敏观测接口**：`GET /api/mcp/servers` 可查看各 MCP Server 连接状态、暴露工具名与风险等级（绝不泄露 `env`、`headers` 或查询参数中的密钥）；`POST /api/mcp/reload` 支持热重载配置。

## 将 MyAgent 作为 MCP Server 接入 Muse（Streamable HTTP `/mcp`）

FastAPI 服务启动后会自动在同端口挂载标准 **Streamable HTTP** MCP Server：
- 本机端点：`http://localhost:8000/mcp`（或 `http://127.0.0.1:8000/mcp`，直达无 `307` 重定向，响应自动附带 `X-Accel-Buffering: no`）。
- 与 Web 工作台共享同一个 `AgentService` 实例：会话历史、长期记忆、ModelGateway 以及已接入的高德地图 / Chrome DevTools MCP 工具完全互通，并按 `session_id` 加细粒度异步锁防止并发写冲突。

### 在 Muse 中添加 MyAgent

1. 启动本地 MyAgent 服务：`py -m app.adapters.web --port 8000`
2. 在 Muse 的 MCP Server 设置中新增 **Streamable HTTP** 服务：
   - **URL**：`http://localhost:8000/mcp`
   - **Headers**：默认未配置 `MYAGENT_MCP_TOKEN` 时留空即可开箱直连；若在 `.env` 中设置了 `MYAGENT_MCP_TOKEN=<secret>`，则添加请求头 `Authorization: Bearer <secret>`。

```json
{
  "mcpServers": {
    "myagent": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

### 暴露的精简工具与资源
- **Tools**：
  - `chat_with_agent(prompt, session_id="", provider="", model="")`：主对话并自动落盘，返回结构化 JSON（含 `reply`、`session_id`、`model_name`、`tool_events`）
  - `side_question(question, parent_session_id="", quote="", side_id="")`：只读侧边追问，不污染主会话与长期记忆
  - `search_memory(query="", limit=10)` / `remember(content, scope="daily")`：检索与写入长期记忆
  - `list_sessions(limit=20)` / `get_session(session_id)`：列出与查看历史会话详情
- **Resources**：
  - `myagent://memory/profile`：读取当前用户 `MEMORY.md` 长期偏好档案

## 命令执行：云端 Docker 沙箱 + 本地反向隧道 Runner + 会话级权限模式

MyAgent 在每个会话中独立支持选择 **工作环境**（`cloud` / `local`）与 **权限模式**（`Request Review` / `Auto` / `Turbo`），严格遵循三层架构：

### 1. 构建云端 Docker 沙箱镜像（服务器）

```bash
docker build -f Dockerfile.sandbox -t myagent-sandbox:latest .
```

- 按 `(user_id, session_id)` 挂载独立隔离目录 `.data/<user_id>/sandbox/<session_id>:/workspace:rw`；
- 强加固启动参数：`--network none`、`--user 1000:1000`、`--read-only`、`--cap-drop ALL`、`--security-opt no-new-privileges:true`、`--memory 512m --memory-swap 512m`、`--cpus 1.0`、`--pids-limit 96`、`--tmpfs /tmp:rw,noexec,nosuid,size=128m`；
- 容器池治理：全局默认最多 `4` 个并发容器、单用户最多 `1` 个活跃容器，空闲 `10` 分钟自动回收，服务启停时按 `--label managed-by=myagent` 清理残留容器；
- 文件库联动：会话上传附件自动同步到 `/workspace/inputs/`，命令写入 `/workspace/outputs/` 的文件自动回流到附件卡片，超 `8000` 字输出自动保存完整脱敏日志到文件库并返回 `full_output_file_id`。

### 2. 连接本地电脑（零依赖反向隧道 `myagent-runner`）

在 Web 端输入框下方点击「本会话环境与权限」→ **生成本地连接命令**，换任意新电脑无需克隆仓库，直接复制一键命令运行（无需 `pip install`，仅需 Python 3.10+）：

```powershell
# Windows PowerShell 一键下载并连接（自动探测 pwsh / PowerShell / CMD）：
irm http://<服务器IP>:8000/api/runner/script -OutFile myagent_runner.py; python myagent_runner.py connect --server http://<服务器IP>:8000 --token <配对令牌> --dir "$PWD"

# Linux / macOS 一键下载并连接：
curl -fsSL http://<服务器IP>:8000/api/runner/script -o myagent_runner.py && python3 myagent_runner.py connect --server http://<服务器IP>:8000 --token <配对令牌> --dir "$PWD"
```

- 主动反向连接服务器 `/ws/runner`，无需公网 IP 或 frp；
- 首次配对后自动将持久重连凭证保存到 `~/.myagent/runner.json`（可加 `--no-save` 关闭），遇到断网、休眠唤醒或服务重启按 `1s -> 2s -> 5s -> 15s` 指数退避自动重连；在网页端点击「断开本地连接」会立即吊销持久凭证；
- 支持 `--shell auto|powershell|pwsh|cmd|bash` 与实时流式输出，支持在对话流中点击「停止命令」强杀单条子进程树并将已输出内容回传给模型继续决策。

### 3. 会话级权限模式与安全底线

- **Request Review（默认）**：每次执行命令在 Web 对话流弹出内联审批卡片，支持 **允许一次 / 信任此类命令（前缀白名单） / 切换 Turbo / 拒绝**；非流式与 `/mcp` 入口无审批通道时立即快速拒绝，不挂起死锁；
- **Auto**：云端 Docker 沙箱可用时自动放行沙箱内命令；本地模式仅自动放行安全只读命令，其余进入审批；
- **Turbo**：本会话免审批直接执行；
- **全模式硬底线**：无论是否开启 `Turbo`，均强制生效 **子进程环境变量净化**、**输出密钥脱敏**、**灾难级命令硬拦截** 以及 **`/btw` 侧边追问物理禁用 `run_command`**。
