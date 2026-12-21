# aistudio-api 系统架构设计

本文档说明 `aistudio-api` 反向代理服务的整体系统架构、各模块职责分工、数据流转管线以及并发调度与反爬绕过机制。

---

## 目录

- [1. 整体架构与分层设计](#1-整体架构与分层设计)
- [2. 核心模块与职责划分](#2-核心模块与职责划分)
- [3. 请求生命周期与执行时序](#3-请求生命周期与执行时序)
- [4. 并发控制与高可用设计](#4-并发控制与高可用设计)
- [5. 跨平台支持与依赖隔离](#5-跨平台支持与依赖隔离)

---

## 1. 整体架构与分层设计

系统采用分层设计（Layered Architecture），划分为 **API 接入层**、**Application 应用服务层**、**Domain 领域层** 与 **Infrastructure 基础设施层**：

```mermaid
flowchart TD
    Client["客户端调用方<br/>(cURL / Python SDK / Web 控制台)"]

    subgraph APILayer ["1. API 接入与路由层 (FastAPI)"]
        RoutesGemini["routes_gemini.py<br/>Gemini v1beta / v1 全量接口"]
        RoutesLive["routes_live.py<br/>Gemini Live WebSocket 桥接"]
        RoutesModels["routes_models.py<br/>模型发现与能力查询"]
        RoutesAccounts["routes_accounts.py<br/>账号与 Cookie 管理"]
        RoutesSystem["routes_system.py<br/>监控、调用记录与配置热重载"]
    end

    subgraph AppLayer ["2. Application 应用服务层"]
        APISvc["api_service_gemini.py<br/>请求生命周期与流式处理"]
        RetryExec["retry_executor.py<br/>403 阶梯自愈与重试策略"]
        Orchestrator["account_orchestrator.py<br/>_switch_lock 防雪崩切号编排"]
        ChatSvc["chat_service.py<br/>多模态请求规范化"]
        AccountRotator["account_rotator.py<br/>模型级 Sticky 调度与 429 隔离"]
        AccountSvc["account_service.py<br/>账号激活与存储用例封装"]
    end

    subgraph DomainLayer ["3. Domain 领域层"]
        Models["models.py<br/>领域模型 (Candidate, ModelOutput)"]
        Errors["errors.py<br/>异常定义 (AuthError, UsageLimitExceeded, TransportError)"]
    end

    subgraph InfraLayer ["4. Infrastructure 基础设施层"]
        subgraph GatewaySub ["协议网关与编解码 (gateway/)"]
            Client["client.py<br/>AIStudioClient 统一门面"]
            Session["session.py<br/>GatewaySession 会话与签名协调"]
            Headers["headers.py<br/>大小写不敏感请求头合并"]
            WireSpec["wire_spec.py<br/>JSPB 索引常量与容器"]
            WireCodec["wire_codec.py<br/>Protobuf-JSON 请求编码器"]
            WireParser["wire_parser.py<br/>Protobuf-JSON 响应解析器"]
            StreamParser["stream_parser.py<br/>增量流式 JSON 状态机解析器"]
            StreamingGateway["streaming.py<br/>增量 SSE 流式管道调度"]
            Transport["transport.py<br/>HTTPStreamTransport 连接池与流式传输"]
            ModelDisc["model_discovery.py<br/>动态模型发现与元数据获取"]
            ModelDefaults["model_defaults.py<br/>配置解析与 mtime 内存缓存"]
            WireTypes["wire_types.py<br/>对话内容与 Part 实体契约"]
        end
        subgraph WaaSub ["WAA 签名子系统 (waa/)"]
            WaaSigner["signer.py<br/>WaaSigner 与 LocalIpcProofSigner 证明生成"]
            WaaDaemon["daemon.py<br/>LocalSignerProcess stdio IPC 子进程管理"]
        end
        subgraph AccountSub ["账号凭据与持久化 (account/)"]
            AccountStore["account_store.py<br/>原子紧凑 JSON 文件凭据库"]
            CookieParser["account/*<br/>Cookie 编解码、凭据缓存与探活"]
        end
    end

    subgraph Upstream ["5. 外部与 Google 上游服务"]
        AIStudio["Google AI Studio<br/>alkalimakersuite-pa"]
        ProofSvc["本地 WAA IPC 签名进程<br/>waa-signer (SpiderMonkey 159)"]
    end

    Client --> APILayer
    APILayer --> AppLayer
    AppLayer --> DomainLayer
    AppLayer --> InfraLayer
    InfraLayer --> DomainLayer
    WaaSub --> ProofSvc
    GatewaySub --> AIStudio
```
---

## 2. 核心模块与职责划分

### 2.1 API 接入层 (`src/aistudio_api/api/`)

| 文件 | 核心职责 |
|---|---|
| `routes_gemini.py` | 对外暴露 `/v1beta` 与 `/v1` 的 `:generateContent`、`:streamGenerateContent`、`:countTokens`、`/decisions`、`/interactions`、`/cachedContents`、`:predict`、`:predictLongRunning` 与 `/operations` 端点 |
| `routes_live.py` | 暴露 `/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent` WebSocket 端点，经 WebChannel 桥接上游 |
| `routes_models.py` | 动态向上游拉取并缓存可用模型列表（`/v1beta/models` 与 `/v1/models`） |
| `routes_accounts.py` | 提供 Cookie 单条/Bundle文件导入、多账号递归探活（`u/0`, `u/1`...）、分组与预设方案、Cookie 轮换续期、手动激活与删除接口 |
| `routes_system.py` | `/health` 探活、调用统计、`/api/call-records` 调用记录查询/清空、调度冷却管理、API Key 管理与 `config.yaml` 热重载 |
| `dependencies.py` | 统一 API 鉴权拦截（`require_api_key` 支持 `?key=`、`x-goog-api-key`、`x-api-key` 或 `Bearer`）与 Web 控制台密码守卫（`require_web_auth`） |

### 2.2 应用服务层 (`src/aistudio_api/application/`)

| 文件 | 核心职责 |
|---|---|
| `chat_service.py` | 将客户端提交的 Gemini 请求转换为内部结构，处理 Base64 媒体、系统提示与工具参数声明 |
| `account_rotator.py` | 负责多账号的 Sticky 黏性调度，按模型维护 429 限流与 403 鉴权异常隔离状态，每日美西午夜重置 |
| `account_orchestrator.py` | 提供全局防雪崩互斥锁（`_switch_lock`），在并发 429 与 403 异常时实现安全有序故障转移切号与单账号在位自愈 |
| `account_service.py` | 账号领域用例（Cookie 保存、批量探活导入、凭据激活）封装，杜绝路由层穿透访问存储私有属性 |
| `api_service_gemini.py` | 编排请求全生命周期，协调 WAA 签名、传输层流式交互及 SSE 响应 |
| `retry_executor.py` | 实现 `Auth403RetryManager` 5 级 403 自愈、异常分类切号与调用历史落盘（特定高负载 503 计入当日用量并禁止重试直接报错提示） |
| `background_tasks.py` | 后台定时刷新订阅等级与 7 分钟周期 `RotateCookies` 续期任务 |
| `call_history.py` | 维护 `data/call_history.jsonl` API 调用记录持久化与条件查询 |
| `cached_contents.py` / `interactions_service.py` / `media_operations.py` | 分别承接 `cachedContents`、`interactions` 以及 `:predict` / `:predictLongRunning` + `/operations` 状态管理 |

### 2.3 领域模型层 (`src/aistudio_api/domain/`)

| 文件 | 核心职责 |
|---|---|
| `models.py` | 领域数据结构定义（`Candidate`, `ModelOutput`, `GeneratedImage`），不耦合外部 Protobuf 数组下标 |
| `errors.py` | 异常体系定义（`SessionExpiredError`, `AuthError`, `UsageLimitExceeded`, `RequestError`, `TransportError` 等） |

### 2.4 基础设施层 (`src/aistudio_api/infrastructure/`)

- **WAA 签名子系统 (`waa/`)**：
  - `signer.py`：提供 `extract_content_digest` 内容哈希计算、`LocalIpcProofSigner` stdio IPC 证明请求客户端以及 `WaaSigner` 门面，固定对齐本地 SpiderMonkey 159 (Firefox 159) 环境特征。
  - `daemon.py`：`LocalSignerProcess` 在服务启动时拉起本地 `waa-signer` 子进程，通过多路复用 NDJSON `stdin`/`stdout` 管道通信，由 OS 管道 EOF、显式 `shutdown` RPC 与 `atexit` 绑定主进程生命周期（不使用 `preexec_fn` / `ctypes` 避免 Termux Bionic 死锁），无本地端口与孤儿进程风险。
- **网关与编解码子系统 (`gateway/`)**：
  - `client.py`：`AIStudioClient` 统一门面，组装请求签名、HTTP 发送、流式生成与会话生命周期。
  - `headers.py`：`merge_header_case_insensitive` 请求头大小写不敏感合并工具，避免 HTTP/2 传输层因大小写差异重复发送同名头（如 `X-Goog-Ext-519733851-Bin`）触发上游 403。
  - `session.py`：`GatewaySession` 与 `SessionContext` 核心，管理内存态账号上下文切换、按账号加锁串行化 WAA 快照签名、凭据代际校验与 HTTP 传输路由。
  - `wire_spec.py`：Protobuf-over-JSON (JSPB) 字段索引枚举与 `JspbArray` 稀疏容器定义。
  - `wire_codec.py`：JSPB 请求结构直接编码、参数组装与内置工具注入。
  - `wire_parser.py`：JSPB 响应解析器，处理 Struct 结构体、ListValue 数组与状态码映射。
  - `wire_types.py`：领域数据结构契约（`AistudioContent`、`AistudioPart`、`AistudioGenerationConfig`）。
  - `stream_parser.py`：流式 JSON 增量状态机解析器，去除 XSSI 前缀并按括号深度切片分块。
  - `transport.py`：`HTTPStreamTransport` 传输层。当 `waa-signer` 运行且未设置 `AISTUDIO_DISABLE_IPC_TRANSPORT` 时，发往 `alkalimakersuite-pa.clients6.google.com/$rpc/` 的请求默认走 IPC `rpc.send`（Firefox 159 uTLS）；否则回退至 `httpx.AsyncClient` HTTP/2 连接池（含每 25s RFC 9113 PING 保活），并在结束或异常时确保关闭底层流。
  - `streaming.py`：流式响应增量 UTF-8 解码、分块解析与传输异常（`TransportError`）映射。
  - `model_discovery.py`：可用模型列表动态探测与本地降级。
  - `model_defaults.py`：模型默认规则解析与 mtime 驱动的内存缓存。
- **账号与持久化子系统 (`account/`)**：
  - `account_store.py`：账号凭据持久化存储（通过临时文件原子替换保障并发安全）。
  - `benefit_tier.py`、`cookie_codec.py`、`credential_cache.py`、`account_prober.py`：订阅层级解析、Cookie 格式编解码、线程安全凭据缓存与多子账号递归探测。
## 3. 请求生命周期与执行时序

从客户端请求到获取流式响应的端到端调用时序：

```mermaid
sequenceDiagram
    autonumber
    actor Client as 客户端调用方
    participant API as FastAPI 路由层
    participant Rotator as AccountRotator
    participant APISvc as api_service_gemini
    participant Facade as AIStudioClient
    participant Session as GatewaySession
    participant Signer as WaaSigner
    participant Codec as WireCodec
    participant Transport as HTTPStreamTransport
    participant Google as Google AI Studio (alkali)

    Client->>API: POST /v1beta/models/gemini-3.7-flash:streamGenerateContent
    API->>Rotator: 获取目标模型可用账号 (Sticky 检查)
    Rotator-->>API: 返回当前可用账号 (如 u/0)
    API->>APISvc: handle_gemini_generate_content(stream=True)
    APISvc->>Facade: stream_generate_content(...)
    Facade->>Session: ensure_ready()
    Session-->>Facade: 返回当前活跃 SessionContext
    Facade->>Session: generate_snapshot(contents, ctx, model)
    Session->>Signer: 计算 SHA-256 内容摘要并通过 stdio IPC 发送 proof.mint
    Signer-->>Session: 返回 !dXaldhL... (WAA 证明 Token)
    Session-->>Facade: 返回 snapshot
    Facade->>Codec: encode_request_body(model, contents, snapshot...)
    Codec-->>Facade: 返回最终组装的 Wire JSON Payload
    Facade->>Transport: send_streaming_request(url, headers, body, auth_user, tier, cookies)
    Transport->>Google: POST /GenerateContent (SAPISIDHASH + Cookie)
    Google-->>Transport: 分块推送字节流 (resp.aiter_bytes)
    Transport-->>Facade: 异步迭代 yield ('chunk', bytes)
    Facade-->>APISvc: 增量 UTF-8 解码与 JSON 分块解析 (stream_parser + wire_parser)
    APISvc-->>Client: SSE 流式分发 (data: {"candidates": [...]})
```

## 4. 并发控制与高可用设计

### 4.1 异步连接池与增量流式解析

- 上游 `$rpc/` 请求默认通过 `waa-signer` 的 `rpc.send`（Firefox 159 uTLS）发送；回退直连模式时通过 `HTTPStreamTransport` 维护共享 `httpx.AsyncClient` HTTP/2 连接池（每 25s 发送 RFC 9113 PING 保活）。
- 流式请求通过 `codecs.getincrementaldecoder("utf-8")` 与 `IncrementalJSONStreamParser` 进行增量解码与括号深度切块，避免多字节 UTF-8 字符跨 chunk 截断乱码。
### 4.2 模型独立限流、订阅等级抢切与 403 阶梯自愈

- **模型级配额隔离与渐进式冷却**：各账号针对不同模型的 429 状态独立记录，单模型额度耗尽不影响其他模型；触发 429 后按次数从短冷却（`60s`）进入 `drip_mode` 渐进冷却（`300s` / `600s`，上限不超过距美西午夜时间）。
- **付费模型订阅抢切（Tier Preemption）**：`ensure_active_account` 根据 `config.yaml` 的 `paid_model_rules` 与 `ListModels` 缓存的 `accessModes`，在请求 Pro / Ultra 专属模型且当前账号订阅等级不足时，自动提前抢切至满足条件的付费账号。
- **5 级 403 阶梯自愈 (`Auth403RetryManager`)**：遇到 `The caller does not have permission` (403) 时累加当前账号 `auth_errors`（调度惩罚权重 `auth_errors * 200.0`），并按 5 级阶梯重试：第 1~2 次原地重放已签名请求；第 3 次先尝试 `RotateCookies` 轮换并以 `forceRecreate=true` 通知签名服务冷重建 Worker 后重新签名；第 4 次再次重签；第 5 次携带 `forceRecreate=true` 切换至备用账号。
- **Sticky 黏性调度与后台 Cookie 轮换**：默认保持当前活跃账号（低于 `stickiness_threshold` 时获得 `-stickiness_bonus` 打分优势），每日美西时间午夜（00:00 PST）自动重置每日统计与限额；后台每 7 分钟巡检并调用 `RotateCookies` 刷新 `__Secure-1PSIDTS` / `SIDCC`，同步更新同源兄弟账号。

### 4.3 防切号雪崩互斥锁 (`_switch_lock`) 与长耗时保活

当多个并发协程同时遭遇 429 限流或 403 权限异常时：
1. 率先获得 `_switch_lock` 的协程执行实质性切号与内存会话上下文切换；
2. 后续排队获得锁的协程通过双重检查（Double-Checked Locking），识别到账号已被切换至健康账号且对当前模型可用，直接复用重试，避免并发异常导致多次无谓切号；
3. 若为单账号或备用账号全部耗尽时，非会话失效场景下自动对当前账号触发在位会话刷新并重新签名重试；
4. **非流式防超时保活**：非流式请求在超过 10 秒未返回时自动切换为 `StreamingResponse`，每 10 秒发送 `\n` 换行保活帧，防止前置反代（如 Cloudflare 524）超时断连。

### 4.4 会话切换、请求上下文绑定与代际隔离

在多账号并发场景下，`GatewaySession` 维护请求级凭据与代际隔离：
1. **内存上下文切换**：触发账号轮换时，`GatewaySession.transition_to_account` 从目标账号的 `auth.json` 与 `meta.json` 加载 Cookie、`auth_user`、`tier` 与 `cookie_id`，构造新的 `SessionContext`；
2. **请求上下文绑定与代际校验**：每个 `PreparedRequest` 在签名时绑定当时的 `SessionContext`（含 `cookie_id` 导入代际），同一账号的签名操作通过 `_signing_locks` 串行化；若请求处理期间账号凭据被重新导入替换，旧请求检测到代际变化后触发 `StaleSessionError` 重新签名，绝不用旧认证结果惩罚或覆盖新凭据。

## 5. 跨平台支持与依赖隔离

| 平台 | 运行模式 | 传输与签名后端 | 内存基准 |
|---|---|---|---|
| **Android (Termux)** | Termux 原生宿主运行 | 本地 `waa-signer` IPC (`rpc.send` uTLS，可回退 `httpx` HTTP/2) | 约 35 - 50 MB |
| **Linux (x86_64 / arm64)** | 原生宿主运行 | 本地 `waa-signer` IPC (`rpc.send` uTLS，可回退 `httpx` HTTP/2) | 约 35 - 50 MB |
| **macOS (Apple Silicon / Intel)** | 原生宿主运行 | 本地 `waa-signer` IPC (`rpc.send` uTLS，可回退 `httpx` HTTP/2) | 约 35 - 50 MB |
| **Windows (x64 / ARM64)** | 原生宿主运行 | 本地 `waa-signer` IPC (`rpc.send` uTLS，可回退 `httpx` HTTP/2) | 约 40 - 60 MB |
| **Docker 容器** | `python:3.11-slim-bookworm` (amd64 / arm64) | 本地 `waa-signer` IPC (`rpc.send` uTLS，可回退 `httpx` HTTP/2) | 约 35 - 50 MB |
> 依赖管理使用 `uv`。由于 PyPI 官方未提供 Android 预编译 wheel，而 Termux 的 TUR 源缺少桌面端 wheel，因此 `uv.lock` 不纳入版本控制：桌面端直接从 PyPI 安装对应 wheel；Termux 环境通过本地 `uv.toml` 使用 TUR 源，避免不同平台的 wheel 源锁定冲突。
