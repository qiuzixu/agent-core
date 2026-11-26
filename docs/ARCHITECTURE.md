# Agent Core 架构

本文描述 `zero-agent-core` 自身的模块边界，以及应用 Agent 如何组装并调用 Core。
图中“应用层”由具体 Agent 项目实现；“Agent Core”零外部平台绑定，不依赖任何具体业务。

## 1. Agent Core 内部架构

```mermaid
flowchart TB
    PUBLIC["公共入口<br/>agent_core.__init__"]

    subgraph CONTRACTS["协议与边界"]
        PROTOCOL["protocol<br/>Message / RunContext / RunEvent<br/>ApprovalRecord / ToolResult"]
        ACCESS["access<br/>AccessContext"]
        PORTS["ports<br/>RunStore / SessionStore / ContextStore / MemoryStore<br/>ApprovalStore / ModelSelectionStore / EventSink"]
        SERIALIZATION["serialization<br/>类型白名单 / Schema 版本 / 迁移"]
        ERRORS["errors<br/>统一异常体系"]
    end

    subgraph ENGINE["执行引擎"]
        RUNTIME["AgentRuntime<br/>Run 生命周期 / 恢复 / 取消"]
        REACT["ReActAgent<br/>Agent Loop / 流式输出"]
        MODES["高级模式<br/>Plan-Execute / Supervisor / Reflexion / Swarm"]
        OUTPUT["AgentOutput<br/>SupportsRun / answer_text"]
        WORKFLOW["StateMachine / NodeExecutionPolicy<br/>重试 / 幂等 / pending write / Mermaid"]
        LEASE["Run Lease<br/>认领 / Heartbeat / 过期接管"]
    end

    subgraph EXTENSION["执行扩展链"]
        MIDDLEWARE["MiddlewareManager"]
        CALLBACKS["CallbackManager<br/>进程内生命周期订阅"]
        GUARDRAILS["Guardrails"]
        HITL["HITL<br/>持久化审批"]
        COMPACTION["Compaction<br/>摘要 / 裁剪 / Spill"]
        OBSERVABILITY["Observability<br/>统计 / Trace"]
    end

    subgraph KNOWLEDGE["文档与检索"]
        DOCUMENTS["Blob / Document / DocumentChunk<br/>Loader / Parser / TextSplitter"]
        RETRIEVAL["Embeddings / Retriever / Reranker"]
        VECTORSTORE["VectorStore<br/>Memory / Chroma / FAISS / pgvector / Qdrant<br/>namespace / metadata / AccessContext"]
    end

    subgraph IO["模型、工具与外部协议"]
        MODEL["ModelProviderRegistry<br/>ModelAdapter / Factory"]
        MODELGOV["Model Governance<br/>限流 / 并发 / 超时 / 熔断 / fallback"]
        STRUCTURED["Structured Output<br/>JSON Schema / decoder / retry"]
        PROVIDERS["OpenAI / Anthropic<br/>Gemini / Ollama"]
        SKILLS["Skills<br/>SkillLoader / SkillRegistry<br/>SkillSpec / SkillActivation"]
        TOOLS["ToolRegistry<br/>ToolExecutor"]
        FUNCTIONS["本地 Function Calling"]
        MCP["McpToolClient<br/>MCP 工具发现与调用"]
        ACP["ACP Server<br/>JSON-RPC / stdio"]
    end

    subgraph STATE["状态与持久化"]
        SESSION["SessionManager<br/>多轮消息历史"]
        CONTEXT["ContextStore<br/>结构化长期上下文"]
        MEMORY["MemoryStore<br/>跨会话记忆 / TTL / 版本 / 检索"]
        CHECKPOINT["Checkpointer<br/>版本 / 回滚 / 恢复"]
        PROMPTS["PromptTemplate / ChatPromptTemplate<br/>PromptRegistry / 版本"]
        STORES["Storage Adapters<br/>Memory / SQLite / PostgreSQL"]
        CACHE["CacheService<br/>Memory / Redis"]
    end

    PUBLIC --> CONTRACTS
    PUBLIC --> ENGINE
    PUBLIC --> CACHE
    PUBLIC --> EXTENSION
    PUBLIC --> KNOWLEDGE
    PUBLIC --> IO
    PUBLIC --> STATE

    RUNTIME --> REACT
    RUNTIME --> LEASE
    RUNTIME --> PORTS
    RUNTIME --> PROTOCOL
    RUNTIME --> CALLBACKS
    REACT --> MIDDLEWARE
    MODES --> OUTPUT
    MODES -. 可嵌套执行 .-> REACT
    RUNTIME -. RunExecutor 归一化终态 .-> MODES
    REACT --> MODEL
    REACT -. 可选治理 .-> MODELGOV
    REACT --> TOOLS
    REACT --> CHECKPOINT
    WORKFLOW --> PORTS
    MODELGOV --> MODEL
    STRUCTURED --> MODEL
    DOCUMENTS --> RETRIEVAL
    RETRIEVAL --> VECTORSTORE
    RETRIEVAL --> ACCESS
    SERIALIZATION --> PROTOCOL
    SERIALIZATION --> DOCUMENTS

    MIDDLEWARE --> GUARDRAILS
    MIDDLEWARE --> HITL
    MIDDLEWARE --> COMPACTION
    MIDDLEWARE --> OBSERVABILITY

    MODEL --> PROVIDERS
    SKILLS --> TOOLS
    SKILLS --> MCP
    TOOLS --> FUNCTIONS
    TOOLS --> MCP
    ACP --> RUNTIME

    SESSION --> PORTS
    CONTEXT --> PORTS
    MEMORY --> PORTS
    CHECKPOINT --> PORTS
    PORTS --> STORES
    LEASE --> STORES
    ACCESS --> RUNTIME
    ACCESS --> SESSION
    ACCESS --> CONTEXT
    ACCESS --> MEMORY
    ACCESS --> HITL
    ERRORS --> ENGINE
    ERRORS --> IO
```

模块责任遵循以下原则：

- `protocol` 只定义跨模块传递的数据结构；
- `ports` 定义依赖接口及接口使用的值对象，具体数据库实现放在 `storage`，禁止反向依赖；
- `runtime` 负责一次 Run 和 Agent Loop，不包含任何业务判断；
- `runtime` 中的高级模式只负责通用编排：计划依赖、Worker 路由、反思修订和白名单 handoff，
  通过 `AgentOutput` 与 `SupportsRun` 组合；`AgentRuntime` 仍负责统一 Run 终态和租约；
- `skills` 负责加载和激活 Skill，应用显式提供本地 Function 和 MCP 客户端绑定；
- `tools` 统一调度本地函数和 MCP 工具，模型只看到统一的 Tool Schema；
- `middleware` 承载可组合的横切能力，例如审批、压缩、安全和可观测性；
- `callbacks` 只观察生命周期事件，与 `EventSink` 共用 `RunEvent`，不能修改执行流程；
- `documents` 定义外部语料及来源定位，`retrieval` 定义检索端口及 Memory、Chroma、FAISS、pgvector、Qdrant
  适配器；具体文档解析平台通过独立扩展包依赖这些协议；
- `serialization` 只恢复白名单类型，不使用 pickle 或输入中的 Python 类路径；
- `workflow` 提供确定性状态机和节点级恢复，上层 Agent 定义具体业务节点；
- `model` 在 Provider 协议外提供可组合的结构化输出与调用治理，不把厂商能力写进 Agent Loop；
- `prompts` 提供安全模板、消息占位符和版本管理，拒绝属性或下标表达式；
- `MemoryStore` 保存跨会话记忆，外部知识语料使用独立的 `Retriever` 和 `VectorStore`；
- Memory 用于测试，SQLite 用于本地开发，PostgreSQL 用于生产多实例部署。

## 2. 应用 Agent 与 Agent Core 的调用关系

```mermaid
flowchart LR
    subgraph CLIENT["客户端"]
        WEB["Web React / CLI / ACP Client"]
    end

    subgraph APP["应用 Agent"]
        API["HTTP / SSE / WebSocket / ACP 适配层"]
        AUTH["认证与租户解析"]
        ASSEMBLY["Agent 组装<br/>配置 / Prompt / 模型 / 中间件"]
        BUSINESS["业务工作流与业务规则"]
        SKILLPACKS["Skill 包<br/>skill.json + SKILL.md"]
        LOCAL["业务 Function"]
        MCPCONFIG["MCP Server 配置"]
    end

    subgraph CORE["Agent Core"]
        ACCESSCTX["AccessContext"]
        SESSIONS["Session / Context"]
        AGENTRUNTIME["AgentRuntime"]
        LOOP["ReActAgent"]
        MODELFACTORY["Model Factory<br/>Governance / Structured Output"]
        SKILLENGINE["SkillLoader / SkillRegistry<br/>加载 / 激活 / 绑定"]
        TOOLING["ToolRegistry / ToolExecutor"]
        MCPCLIENT["MCP Client"]
        APPROVAL["HITL / Workflow"]
        PERSIST["Run / Checkpoint / Lease / Stores"]
        MEMORY["MemoryStore<br/>跨会话长期记忆"]
        KNOWLEDGE["Document / Splitter / Retriever<br/>Embedding / VectorStore"]
        EVENTS["RunEvent<br/>CallbackManager / EventSink"]
    end

    subgraph EXTENSIONS["可选扩展包"]
        MINERUADAPTER["zero-agent-core-mineru<br/>Loader / Parser / Transport"]
        EMBEDDINGADAPTER["zero-agent-core-embeddings<br/>OpenAI / Gemini / Ollama"]
        MULTIAGENT["zero-agent-core-multi-agent<br/>Registry / Router / Supervisor"]
    end

    subgraph EXTERNAL["外部系统"]
        LLM["模型服务"]
        MCPSERVER["MCP Servers"]
        DBS["SQLite / PostgreSQL"]
        CORPUS["文件 / 知识库"]
        MINERU["MinerU HTTP 服务"]
        VECTORDB["向量数据库适配器"]
        SERVICES["业务 API / 数据服务"]
    end

    WEB --> API
    API --> AUTH
    AUTH --> ACCESSCTX
    API --> ASSEMBLY
    ASSEMBLY --> BUSINESS
    ASSEMBLY --> SKILLENGINE
    ASSEMBLY --> MODELFACTORY
    ASSEMBLY --> TOOLING
    ASSEMBLY --> AGENTRUNTIME
    ASSEMBLY --> EMBEDDINGADAPTER
    ASSEMBLY --> MULTIAGENT

    BUSINESS --> AGENTRUNTIME
    SKILLPACKS --> SKILLENGINE
    SKILLENGINE --> TOOLING
    LOCAL --> SKILLENGINE
    MCPCONFIG --> SKILLENGINE
    LOCAL --> TOOLING
    MCPCONFIG --> MCPCLIENT

    ACCESSCTX --> SESSIONS
    ACCESSCTX --> AGENTRUNTIME
    ACCESSCTX --> MULTIAGENT
    AGENTRUNTIME --> SESSIONS
    AGENTRUNTIME --> LOOP
    LOOP --> MODELFACTORY
    LOOP --> TOOLING
    LOOP --> APPROVAL
    MODELFACTORY --> LLM
    MULTIAGENT --> MODELFACTORY
    MULTIAGENT --> AGENTRUNTIME
    MULTIAGENT --> PERSIST
    MULTIAGENT --> EVENTS
    TOOLING --> LOCAL
    TOOLING --> MCPCLIENT
    MCPCLIENT --> MCPSERVER
    LOCAL --> SERVICES
    AGENTRUNTIME --> PERSIST
    BUSINESS --> MEMORY
    CORPUS --> KNOWLEDGE
    CORPUS --> MINERUADAPTER
    BUSINESS --> MINERUADAPTER
    MINERUADAPTER --> KNOWLEDGE
    MINERUADAPTER --> MINERU
    EMBEDDINGADAPTER --> KNOWLEDGE
    EMBEDDINGADAPTER --> LLM
    KNOWLEDGE --> VECTORDB
    BUSINESS --> KNOWLEDGE
    APPROVAL --> PERSIST
    PERSIST --> DBS
    MEMORY --> DBS
    AGENTRUNTIME --> EVENTS
    EVENTS --> API
    API --> WEB
```

应用 Agent 提供具体 Skill 包、Function 实现、MCP 客户端及允许激活的 Skill 集合。Core 的
`SkillLoader` 负责安全加载和校验清单，`SkillRegistry` 负责注册与选择，激活结果把合并后的
instructions 和 Tool Schema 交给 `ReActAgent`。清单不会动态导入 Python 代码。

## 3. 一次 Function Calling / MCP 调用时序

```mermaid
sequenceDiagram
    participant User as 用户
    participant UI as Web Client
    participant App as 应用 Agent API
    participant Session as SessionManager
    participant Runtime as AgentRuntime
    participant ReAct as ReActAgent
    participant Model as ModelAdapter
    participant Tools as ToolExecutor
    participant MCP as MCP Server
    participant Store as Runtime Store

    User->>UI: 发送消息
    UI->>App: 请求 + agent/model/thread
    App->>Session: 加载会话与长期上下文
    App->>Runtime: start/run/stream
    Runtime->>Store: 保存 Run 并认领 Lease
    Runtime->>ReAct: 执行 Agent Loop
    ReAct->>Model: 消息 + Tool Schema

    alt 模型直接回答
        Model-->>ReAct: 文本响应
    else 模型发起 Function Calling
        Model-->>ReAct: tool_calls
        ReAct->>Tools: 并发执行工具
        alt 本地 Function
            Tools->>App: 调用业务函数
            App-->>Tools: 结构化结果
        else MCP Tool
            Tools->>MCP: call_tool
            MCP-->>Tools: MCP 结果
        end
        loop 每个并发工具任务完成
            Tools-->>ReAct: ToolResult
            ReAct->>Store: 保存阶段 Checkpoint 和剩余工具
        end
        ReAct->>Store: 保存完整 Checkpoint
        ReAct->>Model: 工具结果进入下一轮
        Model-->>ReAct: 最终文本
    end

    ReAct-->>Runtime: 完成 / 中断 / 失败
    Runtime->>Store: 保存终态并释放 Lease
    Runtime-->>App: RunEvent / 流式文本
    App-->>UI: SSE / WebSocket / HTTP 响应
    UI-->>User: 展示结果
```

ReAct 包内由 `runtime/react.py` 保持 `ReActAgent` 公共入口和共享 Agent Loop；
`runtime/react_model.py` 负责单轮普通/流式模型调用，`runtime/react_tools.py` 负责
工具批处理与阶段进度回调，`runtime/react_checkpoint.py` 只负责 checkpoint 消息兼容解码。
依赖方向为 `react.py` → 三个内部辅助模块，辅助模块不反向依赖 `ReActAgent`；
外部 `AgentRuntime`、`ToolExecutor` 和 `Checkpointer` 的契约未改变。

## 4. 文档摄取与检索时序

```mermaid
sequenceDiagram
    participant Source as 文档源
    participant Loader as Core TextLoader
    participant Adapter as agent-core-mineru
    participant MinerU as MinerU HTTP 服务
    participant Splitter as TextSplitter
    participant Embed as agent-core-embeddings
    participant Provider as OpenAI / Gemini / Ollama
    participant Vector as VectorStore
    participant Retriever as Retriever
    participant Agent as 应用 Agent

    alt 纯文本
        Source->>Loader: 文本文件
        Loader-->>Splitter: Document + locator + checksum
    else PDF、扫描件或复杂版面
        Source->>Adapter: 文件或 Blob
        Adapter->>MinerU: multipart /file_parse
        MinerU-->>Adapter: Markdown + content_list
        Adapter-->>Splitter: Core Document + locator + checksum
    end
    Splitter->>Embed: DocumentChunk 文本列表
    Embed->>Provider: 批量 embed_documents
    Provider-->>Embed: 文档向量
    Embed-->>Vector: VectorRecord + namespace + access
    Vector-->>Vector: 幂等写入和 metadata 索引

    Agent->>Retriever: RetrievalQuery + AccessContext
    Retriever->>Embed: embed_query
    Embed->>Provider: 查询文本
    Provider-->>Embed: 查询向量
    Embed-->>Retriever: query vector
    Retriever->>Vector: VectorQuery + filter
    Vector-->>Retriever: 有权限的相似结果
    Retriever-->>Agent: RetrievalResult + score + locator
```

Core 内置纯文本 Loader、递归字符切分器、内存 VectorStore、Chroma/FAISS/pgvector/Qdrant 可选适配器和关键词
Retriever。自托管 MinerU HTTP 和模型 Embedding SDK 分别位于独立
`zero-agent-core-mineru`、`zero-agent-core-embeddings` 包；MinerU 服务运行时、
通用 OCR 不属于 Core 基础依赖；四种外部向量后端均通过 optional extras 安装。

## 5. Multi-Agent 协调时序

```mermaid
sequenceDiagram
    participant App as 应用 API
    participant Supervisor as SupervisorAgent
    participant Store as CoordinationStore
    participant Router as AgentRouter
    participant Registry as AgentRegistry
    participant AgentA as 子 Agent A
    participant AgentB as 子 Agent B

    App->>Supervisor: AgentTask + AccessContext
    Supervisor->>Store: 保存 queued 协调实例
    Supervisor->>Router: 目标 / 能力 / 任务文本
    Router-->>Supervisor: RoutingDecision(A)
    Supervisor->>Store: 保存 agent_started + 幂等键
    Supervisor->>Registry: invoke(A, task)
    Registry->>AgentA: AgentInvoker.invoke
    AgentA-->>Registry: AgentResult + HandoffRequest
    Registry-->>Supervisor: 已校验的 AgentResult
    Supervisor->>Store: 保存结果和 handoff 子任务
    Supervisor->>Router: target_agent / capability
    Router-->>Supervisor: RoutingDecision(B)
    Supervisor->>Registry: invoke(B, child task)
    Registry->>AgentB: AgentInvoker.invoke
    AgentB-->>Supervisor: 最终 AgentResult
    Supervisor->>Store: 保存 completed 快照
    Supervisor-->>App: CoordinationExecution
```

`RuntimeAgentInvoker` 把现有 `AgentRuntime` 转成 `AgentInvoker`，并把协调实例、父任务和上一个子
Run 写入调用链。`WorkflowCoordinationStore` 复用 Core 的内存、SQLite、PostgreSQL Workflow Store；
多 Worker 部署可注入 `RunLeaseStore`，防止同一个协调实例同时执行。恢复时优先消费已落库的终态
Agent 结果，未完成调用继续使用原 task id 和幂等键。

## 6. 应用接入示例

```mermaid
flowchart LR
    WEB["Web / CLI / ACP Client"]
    SETTINGS["应用设置<br/>模型 / Skill / MCP 配置"]

    subgraph AGENT["应用 Agent"]
        API["应用 API"]
        BUSINESS["业务编排"]
        CORE["agent-core<br/>Runtime / ReAct / Model / Skills / Tools<br/>Retrieval / Callback / Checkpoint / HITL / ACP"]
        MCP["MCP Client"]
    end

    GW["MCP Server"]
    VIEWER["前端界面"]
    BUSINESSAPI["业务服务"]

    SETTINGS --> WEB
    WEB --> VIEWER
    WEB -->|HTTP / SSE / WebSocket| API
    WEB -->|WebSocket / SSE| GW

    API --> BUSINESS
    API --> CORE
    BUSINESS --> CORE
    CORE --> MCP
    BUSINESS --> BUSINESSAPI
    MCP --> GW

    GW --> VIEWER
```

应用 Agent 直接使用 Core 加载 Skill、注册工具、运行 Agent Loop；
业务层负责提示词、业务工具和业务数据，通过应用适配器把 Core 能力接入自己的协议。
两者读取同一套共享 Skill 清单和指令，但分别注入自己的 Function 与 MCP 客户端，
并分别运行应用 API 和 MCP Server，避免进程与端口冲突。

## 6.5 任务编排（tasks）模块架构

```
API 层（vanilla / 上层 Agent）
  │  TaskEnvelope（intent + payload）
  ▼
TaskQueue.publish() ────────────► RabbitMQ / Memory
  │
  ▼
AgentTaskWorker._process()
  │
  ├── TaskStore.claim()  ←── 原子抢占（lease + attempt_id + fencing_token）
  ├── handler(envelope)  ←── 业务逻辑（上层注册）
  │     ├── 成功 → TaskStore.complete()
  │     ├── 临时失败 → TaskStore.fail() → 重试计数+1
  │     └── 永久失败 → TaskStore.mark_dead() → DLQ
  │
  └── 心跳循环：heartbeat(task_id, fencing_token) 每 10s
       ├── 租约丢失 → 取消旧 handler，拒绝迟到写入
       └── 租约过期 → reclaim_stale(limit) → waiting_retry

AgentTaskRetryScheduler（可选）
  └── 定时扫描 waiting_retry → reschedule → 重新入队
```

### 存储后端

| 环境 | 实现 |
|---|---|
| test | `MemoryAgentTaskStore` + `MemoryTaskQueue` |
| development | `SqliteAgentTaskStore` + `MemoryTaskQueue` |
| production | `PostgresAgentTaskStore` + `RabbitMQTaskQueue` |

## 7. 架构图维护待办

- [ ] **持续任务，不关闭：** 每次修改 `agent-core/src/agent_core/**` 后，在同一提交中检查并更新本文。
- [ ] 模块、公共接口、调用方向、持久化对象、协议或应用接入关系变化时，更新对应 Mermaid 图。
- [ ] 即使图形关系没有变化，也要在下面的同步记录中说明已检查以及无需改图的原因。
- [x] 已实现 Core Skill 系统，并将应用层 Skill 包与 Core 加载、注册、激活职责分开。

### 同步记录

| 日期 | 代码基线 | 架构同步内容 |
| --- | --- | --- |
| 2026-09-26 | `08a5fa1` | 建立 Core 内部架构、应用调用关系、工具调用时序和应用接入拓扑。 |
| 2026-09-26 | 本次提交 | 新增 SkillLoader、SkillRegistry、SkillSpec 和 SkillActivation，并同步应用绑定关系。 |
| 2026-09-26 | 应用 Skill 接入 | 应用 Agent 共享 Skill 包，分别接入手写工具执行器和 LangChain StructuredTool。 |
| 2026-09-26 | Web MCP 动态配置 | Web 端可持久化、测试并重连内置或自定义 MCP 服务；同步浏览器与 Gateway 的连接关系。 |
| 2026-09-26 | Core 边界治理 | 模型选择值对象和唯一存储端口收口到 `ports`；`storage` 仅保留实现，并修复审批持久化与中间件导入环。 |
| 2026-09-27 | 文档站迁移 | VitePress 迁移至 Material for MkDocs；清理 node/pnpm 残留；同步记录补录。 |
| 2026-10-11 | 发行名更名 0.2.0 | 发行名由旧包名更名为 `zero-agent-core`（仅 pyproject/文档/错误提示字符串/OTel tracer 名），导入名与模块边界、调用链、图形关系均不变，无需改图。 |
| 2026-09-27 | Core 通用能力扩展 | 新增结构化输出、模型治理、长期记忆、Prompt 模板、节点执行策略、pending write 与 Mermaid 导出，并同步内部和应用调用关系。 |
| 2026-09-27 | Callback 与 Retrieval Core | 新增统一生命周期回调、文档加载和切分、检索协议、内存向量实现及安全序列化，并同步文档摄取和应用调用关系。 |
| 2026-09-27 | 严格类型检查修复 | 修正可选依赖边界、持久化数据收窄及动态 checkpoint 调用类型；模块关系和调用方向未变化，无需修改架构图。 |
| 2026-09-27 | 向量存储分层 | 新增 Chroma 开发适配器、pgvector 生产适配器和环境工厂，并同步检索与存储调用关系。 |
| 2026-09-27 | MinerU 扩展包 | 新增独立 `zero-agent-core-mineru`，并同步扩展包、Core 与外部解析服务调用关系。 |
| 2026-09-27 | Embedding 扩展包 | 新增 OpenAI、Gemini、Ollama 适配器、执行策略和工厂，并同步检索调用关系。 |
| 2026-09-27 | Multi-Agent 扩展包 | 新增 Agent 注册、规则/模型路由、handoff、协调存储、租约和恢复，并同步应用与多个 Agent 的调用关系。 |
| 2026-09-28 | 双 Agent 运行治理接入 | Vanilla 与 LangGraph 应用接入 Callback、Guardrails、Observability、Prompt/Serializer Registry、时间旅行和 Durable Workflow；Core 模块关系未变化。 |
| 2026-09-28 | 并发观测与失败实例 | Observability 计时改为 `ContextVar` 隔离，Durable runner 可选择返回持久化失败实例；接口仍位于原有模块，无需修改 Mermaid 关系。 |
| 2026-09-28 | 时间旅行持久化修正 | `TimeTravelCheckpointer` 持久化 rollback 指针并补齐整条 thread 删除协议；模块关系与调用方向未变化，无需修改 Mermaid 图。 |
| 2026-09-28 | ACP 源码说明与占位审计 | 在 ACP 源码目录补充协议边界、调用时序、应用接入和空方法审计；没有修改公共接口或调用方向，无需修改 Mermaid 图。 |
| 2026-10-08 | 审查整改 | 审批增加持久化 deadline 和条件状态转换，Run/Workflow 写入增加版本条件，并发工具按完成进度保存 checkpoint；同步更新工具调用时序，模块边界和应用依赖方向不变。 |
| 2026-10-08 | 整改复核修复 | 恢复期回填 RunContext.checkpoint 基底，时间旅行接口增加显式 thread_id 参数，移除批末冗余进度快照；Middleware MODIFY 聚合与 ctx 写入对账；幂等唯一索引升级前预检重复行；HITL 幻影请求按超时收口并补齐过期检查；取消运行记录被吞异常；治理层全熔断预检并限制熔断状态容量。均为模块内部行为修复，公共接口仅对 `get_checkpoint_history`/`rollback_to` 增加可选参数，模块边界和调用方向不变，无需修改 Mermaid 图。 |
| 2026-10-08 | AgentRuntime 自定义执行器 | `AgentRuntime` 新增可选 `run_executor`（公共协议 `RunExecutor`），允许应用接管 Agent 调用而由 Runtime 统一收口状态/事件/持久化/租约；执行器路径的终态由 `_execute` 统一落定。Runtime 对上层职责不变，无需修改 Mermaid 图。 |
| 2026-10-09 | Provider 模块拆分 | `model/providers.py` 单文件按厂商拆分为 `model/providers/` 包（`common` / `openai_compatible` / `anthropic` / `gemini` / `ollama` / `factory`），包 `__init__` 保持原有公共导出集合（`MODEL_PROVIDER_REGISTRY`、四个 Provider 类、`create_llm_provider`、`known_context_window`）与导入路径不变。图中 IO 分组内 `PROVIDERS` 节点为概念级厂商边界，`MODEL --> PROVIDERS` 关系与依赖方向均未变化，无需修改 Mermaid 图。 |
| 2026-10-09 | ReAct 循环共享内核抽取 | `ReActAgent` 的 `_run_loop`/`_stream_loop` 双份实现合并为共享异步生成器内核 `_iterate`：消息构造、checkpoint 恢复、中间件 before/after、工具预算守卫、工具执行与快照保存单点实现，非流式/流式一轮模型调用差异（`llm.chat` vs `stream_chat` 增量归并）与文案集中到私有策略对象 `_LoopMode`；`run`/`stream` 仍为薄包装，对外签名、事件序列与 checkpoint 状态字段不变。同时把 `AgentRuntime` 与 `DurableWorkflowRunner` 的访问校验抽取为 `agent_core.access.enforce_access`（access 包内新增 guard 模块，依赖方向 runtime/workflow → access 与既有方向一致）。均为 runtime 包内部结构与 access 包内公共导出的小幅扩展，模块边界、调用方向与图中 Runtime/ReAct/Model/Store 关系不变，无需修改 Mermaid 图。 |
| 2026-10-09 | SQLite 同步 IO 线程化 | 7 个 SQLite 存储（session/runtime/lease/memory/workflow/context/model_selection）的 async 方法体统一经 `asyncio.to_thread` 放入线程池执行，构造期 DDL/PRAGMA 初始化同样入线程；新增存储包内私有共享模块 `storage/_sqlite_utils.py`（`_run_in_thread`、`sqlite_connection`、`ensure_wal`、`run_sync_in_thread`），统一 `timeout=30.0` 与 WAL 连接参数。存储对象、公共端口与调用方向不变，模块边界不变，无需修改 Mermaid 图。 |
| 2026-10-09 | TimeTravel 文件名清洗与版本容量 | `FileCheckpointer`/`TimeTravelCheckpointer` 的 thread 文件名改为白名单严格清洗（`_sanitize_thread_id`，单射可逆，`list_threads` 经 `_restore_thread_id` 反向还原），`TimeTravelCheckpointer` 新增 `max_versions_per_thread`（默认 100）版本容量上限，追加超限淘汰最旧版本并同步收缩持久化文件。均为模块内部行为修复，公共接口仅增加可选构造参数，模块边界和调用方向不变，无需修改 Mermaid 图。 |
| 2026-10-10 | Anthropic 流式坏参数对齐 | `AnthropicProvider.stream_chat` 对流式累积的工具参数 JSON 解析失败（或解析结果非对象）从静默 `args={}` 改为抛 `ModelInvocationError`，与 `OpenAIProvider` 流式/非流式路径的既有处理对齐。为模块内部错误处理行为修复，公共接口、模块边界与调用方向不变，无需修改 Mermaid 图。 |
| 2026-10-11 | Checkpoint 包内模块拆分 | `checkpoint/store.py` 单文件（689 行）按职责拆分为包内三模块：`naming.py`（thread_id 文件名严格清洗/还原与 `_atomic_write_json` 原子写入，无包内依赖）、`store.py`（`Checkpointer` 协议与 `MemoryCheckpointer`/`FileCheckpointer` 当前快照实现，依赖 naming）、`travel.py`（`CheckpointVersion` 与 `TimeTravelCheckpointer` 版本管理，仅依赖 naming），依赖方向 naming ← store ← travel，无循环导入。包 `__init__` 保持原 5 个公共名（`Checkpointer`、`CheckpointVersion`、`FileCheckpointer`、`MemoryCheckpointer`、`TimeTravelCheckpointer`）导出与导入路径不变，两处测试深导入随之更新（patch 目标改为 `checkpoint.naming.os.replace`，thread hygiene 测试改为从 naming/store/travel 分别导入）。纯代码搬家、零行为改动：图中 checkpoint 以包粒度描述，包对外接口与依赖方向均未变化，无需修改 Mermaid 图。 |
| 2026-10-11 | Anthropic 流式增量取值类型修复 | workspace 合并后 `anthropic` SDK 进入共享 venv，mypy 可见其真实类型，`anthropic.py` 流式循环中 `delta.text`/`delta.partial_json` 的属性直访报 union-attr。改为 getattr 探测与取值使用同一变量（与该文件"不依赖 SDK 私有事件类名、跨版本兼容"的鸭子类型设计一致），零行为变化；模块边界、调用方向与图中关系均不变，无需修改 Mermaid 图。 |
| 2026-10-14 | ReAct Loop 精确死循环守卫 | `ReActAgent` 新增 `max_repeated_tool_calls`，在工具执行前按消息中的工具调用签名检测同一工具同一参数的连续重复；超过阈值会发布 `loop_detected` 并终止。模块边界、调用方向和图形关系未变化，无需修改 Mermaid 图。 |
| 2026-10-17 | Tool priority scheduler | `ToolSpec` 新增 `priority` / `phase`，`ToolRegistry.build_tool_definitions()` 按优先级排序；`ReActAgent._execute_tools()` 按优先级分批执行，高优先级失败会阻断更低优先级工具。模块边界、调用方向和图形关系未变化，无需修改 Mermaid 图。 |
| 2026-10-17 | 业务级挂起重试 | `RunStatus` 新增 `waiting_retry`；`ToolExecutor` 支持工具直接返回 `ToolResult`；ReAct Loop 在 retryable 工具失败时记录 `pending_retry`、更新状态并保留 checkpoint。队列调度/定时唤醒仍未实现。 |
| 2026-10-18 | Workflow execution lineage injection | `DurableWorkflowRunner.start()` now injects `workflow_execution_id` into the graph state so nested ReAct / open_qa runs can persist a parent link. Module boundaries and call direction remain unchanged; no Mermaid update required. |
| 2026-10-18 | Workflow governance stores | `agent_core.storage.governance` 新增 workflow 节点幂等与统一 session event 存储；`DurableWorkflowRunner` 支持 `max_retries`、retryable 节点错误、`waiting_retry`、节点幂等与业务事件旁路存储。框架 checkpoint 协议不变，Mermaid 图形关系无需变更。 |
| 2026-10-17 | Retry scheduler v1 | Memory/SQLite/PostgreSQL Runtime Store 支持 `list_runs_by_status()`；`AgentRuntime` 新增 `resume_due_retries()` 和 `start_retry_scheduler()`，可从 `waiting_retry` checkpoint 唤醒到点任务。消息队列/死信队列仍未实现。 |
| 2026-10-19 | 6 项 ⚠️ 中间件增强（agent-core 层） | 新增 6 个模块：`middleware/parallel_policy.py`（声明式并行策略）、`middleware/resource_rbac.py`（资源级 RBAC）、`middleware/tracing.py`（trace_id 生成/传播）、`middleware/memory_decay.py`（记忆衰减/遗忘）、`middleware/retention.py`（数据过期/轮转）、`observability/health.py`（健康检查聚合）。`ReActAgent` 新增 `parallel_policy` 参数并在优先级批次内执行 `split()` 子批次。均为纯标准库，不引入新依赖。 |
| 2026-10-19 | ParallelToolPolicy max_concurrency 修复 | 修复 `split()` 在无 serial-only 工具时不应用 `max_concurrency` 的遗漏（`if not changed` 分支补齐批次切分逻辑）。 |
| 2026-10-19 | Retention archive_directory 修复 | 修复 `apply_retention()` 轮转分支中 `archive_directory.mkdir()` 引用未定义局部变量的 NameError（应为 `archive_dir`）。 |

## 2026-10-19 新增：4 项 ❌ 中间件补全

| 能力 | agent-core 模块 | vanilla 接线 | 环境变量 |
|---|---|---|---|
| Secrets 密钥管理 | `middleware/secrets.py` | `api/deps.py` `get_secrets_provider()` | `AGENT_SECRETS_*` |
| A2A 多 Agent 通信 | `middleware/a2a.py` | `api/deps.py` A2A 装配 | `AGENT_A2A_*` |
| Agent Self-Check | `middleware/self_check.py` | `api/deps.py` SelfCheckMiddleware | `AGENT_SELF_CHECK_*` |
| 蓝绿/灰度发布 | `middleware/canary.py` | `api/app.py` `HttpCanaryMiddleware` | `AGENT_CANARY_*` |

至此 28 项中间件全部实现（28✅ + 0⚠️ + 0❌）。

| 2026-10-20 | 轻量知识图谱内核 | 新增 ports/knowledge_graph.py 定义 GraphEntity、GraphRelation、KnowledgeGraphStore 协议；新增 storage/knowledge_graph.py 提供 InMemoryKnowledgeGraphStore。通用实体/关系/子图查询进入 Core，业务实体投影仍由上层 Agent 负责；不引入 Neo4j，模块边界与调用方向无需修改 Mermaid 图。 |

| 2026-10-26 | 文档补齐（10-22 ~ 10-26） | 补充工具注册冲突治理、MCP 发现策略 / 描述覆盖 / 重连回调、Admin 动态注入、Admin 状态多后端、可恢复运行存储、运行时 profile 缓存、压缩持久化与熔断、HITL 拆分 / 跨进程合并、中间件优先级与超时、向量存储工厂与 Qdrant 适配器。未改变 Runtime / Tools / Storage / Middleware 的既有依赖方向，模块关系图不变。 |


| 2026-10-30 | 协议演进钩子 | protocol/runtime.py 为 RunEvent / RunContext 增加 schema_version，并为 Run / Approval 状态增加运行时白名单校验。属于协议字段与运行时兜底增强，模块边界、依赖方向和图形关系不变，无需修改 Mermaid 图。 |


| 2026-10-30 | ports 契约增强 | WorkflowStore 引入结构化 WorkflowExecutionData；ModelSelectionStore 增加乐观锁；ConfigCenter.on_change 支持取消订阅；审批状态 Literal 化；KnowledgeGraphStore 返回 GraphEntity / GraphRelation / GraphSubgraph 并由上层负责 HTTP 序列化。未改变 ports → storage 依赖方向和模块边界，Mermaid 图无需修改。 |


| 2026-11-02 | 序列化白名单扩展与安全校验 | serialization/registry.py 新增 GraphEntity / GraphRelation / GraphSubgraph / ModelSelection / AlertPayload / DeadLetterRecord codec；Blob checksum 严格校验、AccessContext 反序列化校验收紧。未改变模块边界和依赖方向，无需修改 Mermaid 图。 |
| 2026-11-03 | Runtime 与 Workflow 可靠性修复 | 修复存储生命周期钩子调用、工作流 retryable/幂等冲突处理、流式 Run 幂等、HITL waiting_approval 状态持久化和统一工具并发限制；同时收紧图谱端口返回类型并清理重复检索协议。运行链路和模块依赖方向未改变，无需修改 Mermaid 图。 |
| 2026-11-03 | Agent 高级模式统一协议 | 新增 `AgentOutput` / `SupportsAnswer` / `answer_text`，让 Plan-Execute、Supervisor、Reflexion、Swarm 可以安全嵌套；高级模式补齐记忆上下文、依赖校验、最终复审和移交历史，`RunExecutor` 统一归一化结果。同步更新 Runtime 执行引擎关系图。 |
| 2026-11-04 | Worker 与运行时可靠性升级 | Task Store 增加 fencing token，Worker 按任务监控心跳并在失租时取消 handler；过期回收按 limit 原子选择，PostgreSQL 幂等创建与其他后端对齐。RunContext 增加全局事件序号和历史裁剪，CallbackManager 支持 handler 超时，新增 RetryingEventSink；Plan-Execute 支持依赖层并行配置，三种高级模式增加上下文长度限制。模块边界和依赖方向不变，无需新增 Mermaid 节点。 |
| 2026-11-04 | 可靠投递与副作用去重 | 新增 `EventOutbox` / Memory/SQLite 实现，Runtime 先记录事件、Sink 成功后确认；新增 `ToolOperationStore` 与稳定 `operation_id`，ReAct 恢复时避免非幂等工具重复执行；PostgreSQL 任务初始化增加 advisory lock 与 schema version。均属于原有 Runtime/Tools/Storage 端口增强，模块边界和依赖方向不变。 |
| 2026-11-09 | MCP 结构化错误透传 | `McpToolError` 增加 `structured_content`，MCP `isError=true` 时保留服务端结构化输出；上层可据此提取业务候选。属于通用 MCP 边界增强，不改变模块依赖方向。 |
| 2026-11-08 | 知识图谱持久化与 GraphRAG 上下文 | KnowledgeGraphStore 增加 SQLite / PostgreSQL 后端与 `search_entities()` 词面检索；上层双端新增 `/graph/context`，把命中实体扩展为受控子图并文本化。Core 边界不变：仍不引入 Neo4j，不承载业务实体投影，模块关系图无需修改。 |
| 2026-11-10 | ACP 会话恢复与事件关联修复 | 权限响应兼容嵌套 `outcome`；ReAct 工具事件透传稳定的 `tool_call_id`；新增可选 `AcpSessionReplayer` 和 `user_message_chunk` 回放，Vanilla 恢复会话时回放持久化历史。Core 仍只承载通用协议与回放端口，模块边界和依赖方向不变。 |
| 2026-11-17 | 非幂等工具未知结果恢复 | SQLite 操作记录增加认领过期时间；过期 `running` 进入 `uncertain`，外部结果核对后由 `reconcile()` 写入终态。失败或超时不再自动释放非幂等操作认领，旧执行者不能覆盖核对结果。属于 Tools/Storage 内部可靠性修复，依赖方向不变。 |
| 2026-11-17 | ReAct 内部职责拆分 | `react.py` 保留公共入口和共享循环；模型轮次、工具批处理及 checkpoint 消息解码分别移入 `react_model.py`、`react_tools.py`、`react_checkpoint.py`。公共 API、运行状态和持久化格式不变；仅新增 Runtime 包内单向依赖。 |
| 2026-11-25 | 存档发现、跨存档搜索与实体键索引 | 新增 `ports/spill.py` 通用归属与存档契约、`storage/spill.py` 进程内默认实现；`compaction/spill.py` 改为兼容入口。压缩域调用通用存储，`SpillRetrievalMiddleware` 在模型调用前瘦身结果并重建目录，模型通过目录、跨存档文本搜索或精确实体键定位快照。业务键提取与请求绑定留在宿主，Core 不包含业务语义。具体边界判定记录在工作区 `docs/spill检索能力边界判定.md`；两端按各自技术栈接线。 |
| 2026-11-25 | Spill 主题发现扩展 | `ports/spill.py` 增加通用 `SpillMetadata`；宿主向默认存储注入元数据投影器，原文和发现线索共用访问范围与生命周期。存档搜索增加分类/主题/别名/来源筛选及元数据文本匹配，输出实际命中字段。分类词表和摘要规则留在宿主的 Spill 投影模块，Core 不增加业务依赖；未扩展知识库或业务执行链路。 |
| 2026-11-25 | Spill 持久存储与失败保护 | `storage/spill_sqlite.py` 新增通用 `SqliteSpillStore`，复用规整与搜索语义，通过 SQLite 事务提交正文、归属与索引；目录分页不读取全量正文，重放相同工具调用复用引用。持久容量满时拒绝新增，保留既有记录；存档失败时 pruner 保留完整原文。应用双端默认装配各自持久实现，项目配置和业务投影留在应用；Core 公共端口与依赖方向不变。 |
