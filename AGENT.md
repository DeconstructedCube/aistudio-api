# 智能体协作与开发规范 (AGENT.md)

本文档面向所有参与本项目的代码代理（Coding Agents）与开发者，明确核心架构共识、运行环境约束与代码规范。

---

## 目录

- [1. 核心架构与设计原则](#1-核心架构与设计原则)
- [2. 运行时与环境约束 (Termux)](#2-运行时与环境约束-termux)
- [3. 代码质量与类型规范](#3-代码质量与类型规范)
- [4. 并发安全与多账号守则](#4-并发安全与多账号守则)
- [5. 代码结构索引](#5-代码结构索引)

---

## 1. 核心架构与设计原则

`aistudio-api` 是 Google AI Studio 反向代理网关，提供原生 **Gemini API 兼容接口**（`/v1beta/...`）。

- **Gemini 协议实现**：实现 Gemini 官方 `/v1beta/...` 与 `/v1/...` 接口规范（包含 thinking、multimodal、image-generation、function calling、`countTokens`、`decisions`、`interactions`、`cachedContents`、`:predict` / `:predictLongRunning` + `/operations` 与 Gemini Live WebSocket），不引入其他厂商的协议转译层。
- **无浏览器 WAA 签名与传输架构**：通过本地 `waa-signer` 子进程（嵌入式 SpiderMonkey 159 + Firefox 159 DOM 宿主）经 `stdin`/`stdout` 多路复用 NDJSON IPC 提供 `proof.mint` 与 `rpc.send`（Go uTLS + Firefox 159 ClientHello），并在禁用 IPC 传输时回退至 `httpx` HTTP/2 异步连接池（含 25s RFC 9113 PING 保活）。
- **代码即事实标准（Code as Ground Truth）**：以通过测试验证的代码为准。当文档与代码逻辑不一致时，以代码为准并同步更新文档。
- **接口契约优先（Contract over Brittle Mocks）**：测试应对齐公共接口契约，避免耦合私有属性。
- **协议索引常量化（No Magic Numbers）**：Protobuf-over-JSON 数组下标统一定义为 `wire_spec.py` 中的具名常量或枚举。

## 2. 运行时与环境约束 (Termux)

Python 工具链直接运行在 Termux 宿主（通过 `uv` 管理虚拟环境），通过纯 HTTP/2 与 WAA 证明接口完成全部签名与推理通信。

### 2.1 环境准备与启动流程

```bash
# 一键初始化依赖并编译本地 waa-signer
bash install.sh

# 启动服务
bash start.sh
```

> [!NOTE]
> `uv` 会解析预编译 wheel 源，避免在 Termux 环境因编译 Rust 消耗过多内存导致 OOM。
### 2.2 前端构建与管理

- 前端位于 `web/` 目录，基于 Vite + Vue 3 + TypeScript + Tailwind CSS。
- 依赖管理与构建使用 `bun`（`bun run dev`、`bun run build`、`bun run lint`、`bun run type-check`）。
- 生产构建产物输出至 `src/aistudio_api/static/`，由 FastAPI 托管（`Dockerfile` 内已集成 Bun 多阶段构建）。

### 2.3 常见排错

| 现象 | 原因 | 处理方案 |
|---|---|---|
| `[Errno 98] address already in use` | 端口被占用或上一次服务未完全退出 | 执行 `pkill -f 'main.py server'` 后重试，或指定 `--port <other_port>` |
| `pydantic-core` 报 `GLIBC_X.Y not found` | 使用了系统 pip 安装而非 `uv` | 清理 `.venv/` 后重新执行 `uv sync` |

### 2.4 临时文件与目录规范 (Termux)

- **避免硬编码 `/tmp`**：Android Termux 环境中不存在系统级 `/tmp` 目录。在代码、测试、脚本或临时分析中严禁硬编码 `/tmp/`，否则会引发 `FileNotFoundError: [Errno 2] No such file or directory: '/tmp'`。
- **统一使用 `tempfile` / `$TMPDIR`**：所有临时目录或文件操作必须通过 `tempfile.gettempdir()` 或 `tempfile.mkdtemp()` 创建（自动安全解析至 `$TMPDIR` 即 `/data/data/com.termux/files/usr/tmp`），并在操作完成后通过 `try...finally` 与 `shutil.rmtree` 及时清理。
---

## 3. 代码质量与类型规范

本项目启用了严格的静态类型检查与代码质量工具链：

### 3.1 类型安全要求

- **避免 `Any` 滥用**：在公共接口、领域模型与核心流程中避免无约束的 `Any`。
- **未知数据收窄**：对于动态解析的数据，使用 `object` 配合 `isinstance` 进行类型收窄。
- **结构化定义**：数据结构使用具名 dataclass（如 `NormalizedGeminiRequest`、`AccountMeta`）或明确泛型类型标注（如 `dict[str, object]`）。

### 3.2 Ruff 代码风格与规范配置

项目采用 Ruff 作为统一的 Python 代码风格与 Lint 工具，并在 `pyproject.toml` 中开启了严格的规则检查：

- **激活规则集**：
  - `E` / `W` (pycodestyle 错误与警告)
  - `F` (Pyflakes 代码逻辑错误)
  - `I` (isort 自动 import 排序)
  - `B` (flake8-bugbear 常见陷阱与 Bug 预防)
  - `C4` (flake8-comprehensions 列表推导式优化)
  - `UP` (pyupgrade Python 3.11+ 语法升级)
  - `SIM` (flake8-simplify 代码精简，强制 `contextlib.suppress` 替代 `try-except-pass`)
  - `PTH` (flake8-use-pathlib 规范使用 Pathlib)
  - `RUF` (Ruff 专有规则检查)
  - `ASYNC` (flake8-async 异步编程反模式检查，如 `asyncio.Event` 替代轮询睡眠)
  - `PIE` (flake8-pie 冗余代码消除)
  - `Q` / `RSE` / `RET` (引号、raise 括号与返回值规范)
  - `A` (内建函数命名防覆盖)
  - `YTT` (flake8-2020 版本兼容性检查)
  - `T10` (flake8-debugger 调试断点检查)
  - `ARG` (flake8-unused-arguments 未使用参数检查)
  - `PGH` (pygrep-hooks 规范检查)
  - `G` / `ISC` / `ICN` (logging 格式化、隐式字符串拼接与 import 别名规范)
- **全局豁免（均有明确理由）**：
  - `B008`：FastAPI `Depends()` 注入参数的标准模式
  - `RUF001` / `RUF002` / `RUF003`：注释与文档字符串中的中文全角标点（项目文档语言为中文）
  - `ASYNC109` / `ASYNC230` / `ASYNC240`：异步函数中的超时参数与本地文件访问（单机自托管场景）
  - `E501`：行宽由 formatter 统一处理
- **按文件豁免**：`main.py` 豁免 `E402`（启动时需先注入 `sys.path`）；`src/aistudio_api/infrastructure/account/account_store.py` 豁免 `PTH`；`tests/**` 豁免动态测试规则
- **检查与格式化指令**：
  ```bash
  # 代码风格与 Lint 检查
  uv run ruff check .
  # 自动格式化与 import 排序修复
  uv run ruff check . --fix
  # 代码格式校验
  uv run ruff format --check .
  ```
### 3.3 智能体工具调用与开发工作守则

为保障代码修改的准确性、交互效率并最大化利用大上下文模型能力，智能体与开发者必须严格遵循以下高优先级操作准则：

1. **优先读取完整文件，严禁滥用范围截断与 raw（Full Reads Only）**：
   - 查看代码、测试及文档文件时，**一律使用完整的相对文件路径读取完整文件**。
   - **严禁无端添加行号范围选择器（如 `:1-50`）或 `:raw`**，避免局部切片截断导致上下文断裂、误判函数边界，或由于行号漂移造成后续 `edit` 命中失败被拦截。
2. **批量并发读取（Batch Parallel Reads）**：
   - 涉及多个独立文件、测试文件或模块的调研比对时，在单个响应轮次中同时并发发起多个 `read` 调用。
   - 避免逐个串行读取导致多轮调用消耗上下文与拖慢交互。
3. **严禁滥用 `eval` 执行文件查看（No Eval Abuse）**：
   - 查看文件内容、定位符号与阅读代码必须使用专业的 `read` / `grep` 工具，**严禁使用 `eval` 编写 Python 文件读取脚本来替代 `read`**。
   - `eval` 仅限用于必要的复杂内存原型运算、即时逻辑求值或重现动态执行结果，非必要绝不滥用。
4. **统一强制使用 `uv` 工具链（Enforce uv）**：
   - 执行 Python 脚本、测试套件（`uv run pytest`）、代码检查（`uv run ruff check .`）与包同步（`uv sync`）**一律通过 `uv` 调用**。
   - 严禁调用系统裸 `python`、`python3` 或 `pip`，确保所有依赖与环境均在受控的虚拟环境内运行。
5. **任务清单 (todo) 保持敏捷与批量操作**：
   - 待办事项完成时，**允许并鼓励一次性全部批量划掉**，严禁机械地一轮交互只标记一个任务。
   - 专注推动实质性工程进展，避免频繁产生仅包含待办状态翻转的无效上下文。
6. **精炼克制（No Bloat）**：
   - 方案设计、代码修改与文档更新直击痛点。
   - 避免引入形式主义的胶水层、过度抽象与冗余样板代码，保持代码与文档紧凑精炼。
7. **交付前全量审查完整 diff（Review Full Diff）**：
   - 每次提交或报告完成前，**必须完整查看整个 `git diff`（不带行数折叠与省略）**，逐行确认所有改动准确无误、没有残留调试代码或意外破损。
   - 确保 `uv run ruff check .`、`uv tool run pyright src tests`、`uv run pytest` 和 `bash waa-signer/build.sh --test` 全部零报错通过后再行提交。
8. **微创编辑优先与 Diff 审计守则（Prefer Edit & Mandatory Diff Inspection）**：
   - 局部功能调整或代码重构**一律优先使用精准微创的 `edit`**，避免全文件重写引入非预期的代码格式漂移与无关变动。
   - 仅在新建文件或结构彻底颠覆时使用 `write`。**使用 `write` 进行文件覆盖后，必须在第一时间执行 `git diff` 进行全量逐行审计**，确保无意外功能遗漏、截断或回退。
9. **零 Shim 容忍与干净重构（Clean Cutover Refactoring）**：
   - 重构内部函数或类方法签名时，必须实施**一步到位的原子切换（Atomic Cutover）**。
   - **严禁保留 `@deprecated` 向下兼容存根、无意义的历史 shim 别名包装或 `_unused_*` 废弃形参**；全库一次性完整迁移所有调用方和对应测试断言。

### 3.4 自动化检查命令与执行守则

在提交代码改动前，必须确保以下工具链检查通过：

| 工具 / 阶段 | 命令 | 判定标准 |
|---|---|---|
| **Python 代码风格与 Lint** | `uv run ruff check .` | 0 errors |
| **Python 代码格式化** | `uv run ruff format --check .` | 全部文件已格式化 |
| **Python 类型检查** | `uv tool run pyright src tests` | 0 errors（以根目录 `pyrightconfig.json` 为准） |
| **Python 单元测试** | `uv run pytest` | 全部通过 |
| **前端代码规范** | `cd web && bun run lint` | 0 errors, 0 warnings |
| **前端类型检查** | `cd web && bun run type-check` | 0 errors |
| **前端生产构建** | `cd web && bun run build` | 构建成功并更新 static 产物 |
> [!NOTE]
> **跨平台原生二进制依赖与开发工具**：
> - `pydantic-core` 等依赖在 PyPI 上无预编译 Android wheel，而 Termux 的 TUR 源无桌面端 wheel。因此 `uv.lock` 纳入 `.gitignore`：桌面端直接从 PyPI 安装对应 wheel；Termux 端通过 `setup-env.sh` 生成本地 `uv.toml` 使用 TUR 源，避免不同平台的 wheel 源锁定冲突，各平台均直接使用二进制 wheel 避免源码编译。
> - `ruff` 作为开发阶段的 Lint 工具，在 `pyproject.toml` 的 dev 依赖中配置了平台标记 `ruff>=0.8.0; sys_platform != 'android'`；桌面平台（Linux / macOS / Windows）执行 `uv sync --extra dev` 时直接自 PyPI 下载预编译 wheel。而在 Android Termux 环境下，TUR 并未打包 ruff 的 PyPI wheel，开发者可通过 Termux 原生包管理器 `pkg install -y ruff` 直接获得编译好的 aarch64 native 二进制，`setup-env.sh` 会自动建立 `.venv/bin/ruff` 软链以便在虚拟环境中直接调用，普通用户生产运行无需安装。

> [!TIP]
> **避免无效重跑**：若在当前交互轮次中未发生代码或配置文件的实质性变动，无需重复执行全量类型与测试套件检查。

## 4. 并发安全与多账号守则

> [!IMPORTANT]
> 1. **原子化文件写入**：所有 JSON 状态文件（`registry.json`、`auth.json`、`meta.json`、`stats.json`、`rotator_state.json`）必须使用 `common.atomic_write_json`（写入临时文件后通过 `Path.replace` 替换），防止并发写入截断。
> 2. **内存会话切换**：切换账号时，`GatewaySession` 直接加载目标账号的 Cookie 与 `auth_user` / `tier` 元数据并更新 `SessionContext`。
> 3. **单请求独立快照签名**：每次请求根据 `contents` 计算 SHA-256 摘要，并调用 `WaaSigner` 生成新的一次性 `!` 前缀证明令牌，不跨请求复用。
> 4. **403 阶梯自愈与代际隔离**：遇到 `The caller does not have permission` (403) 时，由 `Auth403RetryManager`（`application/retry_executor.py`）执行 5 级重试（第 1~2 次原地重放，第 3 次尝试 `RotateCookies` 轮换并以 `forceRecreate=true` 冷重建 Worker 后重签，第 4 次再次重签，第 5 次携带 `forceRecreate=true` 切号故障转移），同时累加 `auth_errors`（调度惩罚权重 +200）。所有异步重试、轮换与写回操作均校验 `cookie_id` 代际（过期请求抛出 `StaleSessionError`），防止旧结果覆盖新导入凭据。
> 5. **Cookie 过滤与轮换**：导入 Cookie 时通过 `DISCARDABLE_IMPORT_COOKIE_NAMES` 过滤遥测/设备绑定项（`OSID`、`__Secure-OSID`、`_ga`、`_gid`、`NID`、`AEC` 等）与非白名单 `__Host-*` 项；保留 `SIDCC`、`__Secure-1PSIDCC`、`__Secure-3PSIDCC`、`__Secure-1PSIDTS`、`__Secure-3PSIDTS` 等滚动会话凭据并每 7 分钟通过 `RotateCookies` 续期同步至同源兄弟账号；向上游发请求时通过 `MINIMAL_COOKIE_WHITELIST` 仅携带核心认证项。
> 6. **接口路由与缓存控制**：账号管理 REST 接口位于 `/api/accounts`（兼容 `/accounts`），SPA 与 API 响应下发 `Vary: Accept` 与 `Cache-Control: no-store`。

## 5. 代码结构索引

```text
aistudio-api/
├── web/                           # Web 管理控制台 (Vite + Vue 3 + TS + Tailwind)
│   ├── src/
│   │   ├── api/                   # REST 请求封装 (auth, accounts, system, client)
│   │   ├── types/                 # TypeScript 类型契约
│   │   ├── stores/                # Pinia 状态管理
│   │   ├── components/            # UI 与业务解耦组件
│   │   ├── views/                 # 页面路由视图 (Dashboard, Accounts, CallLogs, Settings, Login)
│   │   └── router/                # Vue Router 路由与守卫
│   └── vite.config.ts             # 构建配置 (输出至 src/aistudio_api/static)
├── src/aistudio_api/
│   ├── api/                       # HTTP/WebSocket 接口层 (FastAPI)
│   │   ├── app.py                 # 应用生命周期与静态托管
│   │   ├── dependencies.py        # API Key 与 Token 鉴权注入
│   │   ├── middlewares.py         # 日志/转储与 SPA 导航中间件
│   │   ├── routes_gemini.py       # /v1beta 与 /v1 的 generateContent/countTokens/decisions/interactions/cachedContents/predict 路由
│   │   ├── routes_live.py         # Gemini Live BidiGenerateContent WebSocket 桥接路由
│   │   ├── routes_models.py       # /v1beta/models 与 /v1/models 模型发现路由
│   │   ├── routes_accounts.py     # 账号管理与探活路由
│   │   ├── routes_system.py       # 监控指标、调用记录、日志配置与 config.yaml 热重载路由
│   │   ├── sse.py                 # SSE 编码辅助工具
│   │   ├── state.py               # 运行时全局单例容器 (RuntimeState)
│   │   ├── schemas.py             # API 请求与校验模型
│   │   ├── responses.py           # Gemini API 响应格式化辅助工具
│   │   └── response_models.py     # API Pydantic 响应模型
│   ├── application/               # 业务应用层
│   │   ├── account_rotator.py     # 黏性账号调度器 (按模型记录 429 与太平洋午夜重置)
│   │   ├── account_service.py     # 账号存储与激活上下文协调
│   │   ├── account_orchestrator.py# _switch_lock 切号互斥与故障转移编排
│   │   ├── api_service_gemini.py  # Gemini 请求生命周期与流式处理
│   │   ├── background_tasks.py    # 定时等级刷新与 7 分钟 Cookie 轮换任务
│   │   ├── cached_contents.py     # CachedContents 存储与请求展开
│   │   ├── call_history.py        # 调用历史 JSONL 记录与查询 (call_history.jsonl)
│   │   ├── chat_service.py        # 消息规范化与多模态数据处理
│   │   ├── error_classifier.py    # 错误分类、冷却与 Gemini 错误映射
│   │   ├── interactions_service.py# Interactions API 会话与流式编排
│   │   ├── media_operations.py    # :predict / :predictLongRunning 与 /operations 任务存储
│   │   ├── request_normalizers.py # Gemini 请求参数与 Schema 规范化
│   │   └── retry_executor.py      # 403 阶梯自愈重试 (Auth403RetryManager) 与异常切号策略
│   ├── domain/                    # 领域模型与异常定义
│   │   ├── errors.py              # 业务异常定义 (AuthError, UsageLimitExceeded, TransportError 等)
│   │   └── models.py              # 领域数据结构 (Candidate, ModelOutput 等)
│   ├── infrastructure/            # 基础设施层
│   │   ├── account/               # 订阅层级、Cookie 编解码、凭据缓存、探活与存储 (account_store, benefit_tier, cookie_codec, credential_cache, account_prober, cookie_sync, preset_store)
│   │   ├── config/                # YAML 配置持久化与模型规则解析 (yaml_store, model_rules)
│   │   ├── utils/                 # 原子写入、公共工具与日志/转储控制 (common, logger)
│   │   ├── waa/                   # 本地 WAA IPC 证明客户端 (signer) 与子进程生命周期管理 (daemon)
│   │   └── gateway/               # 会话管理 (session)、请求头大小写合并 (headers)、IPC/HTTP2 传输层 (transport)、模型发现与默认规则 (model_discovery, model_defaults)、辅助解析与续写 (auxiliary_parser, continuation, interactions_rpc, media_audio, schema_encoder)、Wire 编解码与流式管道 (wire_spec, wire_types, wire_codec, wire_parser, stream_parser, streaming)
├── waa-signer/                    # 本地 Go WAA IPC 签名器 (SpiderMonkey 159 + Firefox 159 DOM)
│   ├── build.sh / build.bat / build.ps1 # 跨平台一键自动下载依赖与静态构建/测试脚本
│   ├── cmd/waa-signer/            # stdio NDJSON IPC 入口 (main.go, ipc.go, rpc_handlers.go, prompts_headers.go, cookie_match.go, pool.go: health, proof.mint, rpc.send, rpc.cancel, shutdown)
│   └── internal/                  # WAA 解释器、SpiderMonkey CGO 绑定与 uTLS 网络栈
├── install.sh / start.sh          # Unix (Termux / Linux / macOS) 统一安装编译与启动入口
├── install.bat / start.bat        # Windows 统一安装编译与启动入口
├── scripts/
│   ├── setup-env.sh               # Linux/Termux 环境自动检测与 TUR 源配置脚本
│   ├── setup-env.ps1              # Windows PowerShell 环境初始化与依赖检查脚本
│   ├── install.ps1                # Windows 统一安装编排脚本
│   └── waa_vm_inspector.js        # WAA 虚拟机 AST 规格提取、五阶段符号反汇编与 Proof 解码 CLI 工具
├── docs/
│   ├── ARCHITECTURE.md            # 系统整体分层架构与并发控制设计
│   ├── BOTGUARD_VERIFICATION_CHAIN.md # BotGuard 验证交互链路规范
│   ├── WAA_VM_ARCHITECTURE.md     # WAA 字节码虚拟机 ISA、密钥派生、打分蜜罐与 TLV 签名协议规范
│   └── WIRE_SPECIFICATION.md      # Protobuf-over-JSON (JSPB) 数组索引规范
├── config.yaml                    # 模型规则与工具默认行为配置 (支持在线热重载)
├── main.py                        # 本地统一启动入口
└── tests/                         # 单元测试套件
    ├── conftest.py                # 测试目录隔离配置 (monkeypatch AISTUDIO_* 数据目录)
    ├── fixtures/                  # 真实 Protobuf JSON 请求与响应报文
    └── unit/                      # 按职责严格划分的单元测试模块
        ├── test_account_*         # 账号调度、并发轮换防雪崩与凭据导入
        ├── test_api_*             # API 鉴权、响应序列化与模型/系统路由
        ├── test_gateway_*         # 网关会话、WAA 签名与 HTTP 流式传输
        └── test_wire_*            # Protobuf-over-JSON 编解码、流式解析与模型规则
```
