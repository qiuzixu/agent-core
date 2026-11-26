# Agent Core 已实现能力

本文只记录 `zero-agent-core` 已经实现并可被其他 Agent 项目复用的能力。
地图控制、业务规则、业务 API、前端页面等应用能力不属于 Agent Core。
整体模块关系和应用调用链见 [Agent Core 架构](ARCHITECTURE.md)。

## 1. 核心定位

Agent Core 是一套零外部平台绑定的手写 Agent 运行时内核。
它负责模型、Skill、工具、Agent Loop、运行生命周期、上下文、记忆、审批、工作流、持久化、
可观测性和 ACP 协议。上层项目负责业务工具、业务规则、提示词和应用接口。

## 2. 能力总览

| 模块 | 已实现能力 | 主要公开接口 |
| --- | --- | --- |
| `runtime` | ReAct Agent Loop、Plan-Execute、Supervisor、Reflexion、Swarm、同步/流式运行、后台 Run、取消、checkpoint 恢复和 Worker 租约 | `ReActAgent`、`AgentRuntime`、`AgentMode`、`AgentOutput` |
| `protocol` | 消息、运行上下文、运行事件、审批、工具结果和能力声明 | `Message`、`RunContext`、`RunEvent`、`ApprovalRecord`、`ToolResult`、`AgentCapabilities` |
| `model` | 模型协议、Provider 注册表、统一工厂、结构化输出、限流、并发、默认超时、按 scope 熔断和 fallback | `ModelAdapter`、`StructuredOutputSpec`、`GovernedModelAdapter` |
| `skills` | Skill 清单加载、严格校验、注册、按需激活及 Function/MCP 绑定 | `SkillLoader`、`SkillRegistry`、`SkillSpec`、`SkillActivation` |
| `tools` | 工具注册、Schema、参数基础校验、超时、单个和批量并发执行；非幂等工具稳定 `operation_id` 与结果去重 | `ToolRegistry`、`ToolExecutor`、`ToolSpec` |
| `mcp` | MCP 工具发现和调用、超时及统一错误 | `McpToolClient`、`McpToolCaller` |
| `middleware` | Agent、模型和工具执行前后的扩展链 | `Middleware`、`MiddlewareManager` |
| `callbacks` | 进程内生命周期事件订阅、同步/异步函数包装、订阅者超时和故障隔离 | `CallbackHandler`、`CallbackManager` |
| `documents` | Blob、文档、片段、来源定位、纯文本加载和递归字符切分 | `Document`、`TextLoader`、`RecursiveCharacterTextSplitter` |
| `retrieval` | 检索协议、Memory/Chroma/FAISS/pgvector/Qdrant 存储及环境工厂 | `Embeddings`、`EmbeddingRetriever`、`create_vector_store` |
| `serialization` | 显式白名单、类型标识、Schema 版本和迁移函数 | `SerializerRegistry`、`SerializedEnvelope` |
| `compaction` | Token 估算、历史摘要、消息裁剪、工具结果瘦身、spill 和超长恢复 | `CompactionMiddleware`、`TokenLimitMiddleware`、`SpillStore` |
| `cache` | 进程内 TTL/LRU 缓存、请求合并、可选 Redis 后端和统一工厂 | `CacheService`、`MemoryCache`、`RedisCache`、`create_cache_service` |
| `checkpoint` | Memory/SQLite/PostgreSQL checkpoint、历史版本、回滚和时间旅行 | `MemoryCheckpointer`、`SqliteCheckpointer`、`PostgresCheckpointer`、`TimeTravelCheckpointer`、`create_checkpointer` |
| `hitl` | 人工审批请求、持久化 deadline、条件状态转换、超时、跨进程决策同步和中间件接入 | `ApprovalQueue`、`HumanInTheLoopMiddleware` |
| `workflow` | 异步状态机、节点策略、重试、超时、幂等、pending write、恢复和 Mermaid 导出 | `StateMachine`、`NodeExecutionPolicy`、`DurableWorkflowRunner` |
| `multi-agent` 扩展 | Agent 注册、权限过滤、规则/模型路由、handoff、父子 Run、预算、租约和恢复 | `AgentRegistry`、`multi-agent.SupervisorAgent`、`RuntimeAgentInvoker` |
| `storage` | 会话、上下文、长期记忆、Run、审批、模型选择、工作流实例、事件 Outbox 和工具操作结果持久化 | 各类 `Memory*`、`Sqlite*`、`Postgres*Store` |
| `guardrails` | 关键词、长度、PII 脱敏和输出格式检查 | `GuardrailsMiddleware` |
| `prompts` | 安全文本/聊天模板、消息占位符、partial、Prompt 版本和历史查询 | `PromptTemplate`、`ChatPromptTemplate`、`PromptRegistry` |
| `observability` | 并发隔离的模型/工具耗时、调用计数、Thread/Agent 统计和可选 OTel | `ObservabilityMiddleware`、`setup_tracing` |
| `access` | 用户和租户访问上下文，共享的严格模式/归属/身份访问校验 | `AccessContext`、`enforce_access` |
| `ports` | 存储、审批、事件、Event Outbox、工具操作去重、模型选择、图谱、服务注册和配置中心等依赖倒置接口 | `RunStore`、`SessionStore`、`WorkflowExecutionData`、`GraphSubgraph`、`ModelSelectionStore`、`ConfigCenter`、`EventSink`、`EventOutbox`、`ToolOperationStore` |
| `acp` | ACP JSON-RPC/stdio、会话、提示、更新、取消和审批请求 | `AcpStdioServer`、`AcpBackend` |

## 3. Agent Loop 和运行生命周期

`ReActAgent` 已实现完整的手写 Agent Loop：

- 调用模型并解析文本与工具调用；
- 执行一批工具调用，支持并发执行；
- 把工具结果写回消息历史后进入下一轮模型调用；
- 普通运行和逐块流式输出；
- 最大迭代次数和最大工具调用次数保护；
- 每轮运行事件、状态和 checkpoint 更新；
- 并发工具按完成进度保存阶段快照，恢复时只继续尚未完成的工具；
- 可选精确死循环守卫：同一工具同一参数连续调用超过阈值时强制终止；
- 工具审批、中间件停止和异常状态收敛；
- 可选 `priority` / `phase` 元数据：工具定义按优先级排序，Agent Loop 按优先级分批执行；
- 高优先级工具失败时，阻断更低优先级工具，避免继续产生无效副作用；
- 业务级挂起：`retryable` 工具失败可进入 `waiting_retry`，状态、参数和重试信息保留在 checkpoint；
- 后台 retry scheduler：`AgentRuntime.resume_due_retries()` 可唤醒到点任务；可选 `start_retry_scheduler()` 提供内置轮询；
- 上下文超长后压缩并重试模型调用。

ReAct 的实现按职责分布在 `runtime/react.py`（公共入口、共享循环和 Run 生命周期）、
`runtime/react_model.py`（普通/流式模型调用与增量归并）、`runtime/react_tools.py`
（工具优先级、并发执行和结果回填）、`runtime/react_checkpoint.py`（旧版与当前 checkpoint
消息解码）。公共 `ReActAgent` 构造和运行接口不变。

`AgentRuntime` 在 Agent Loop 外提供 Run 生命周期：

- 创建后台 Run 或同步等待 Run；
- 查询、等待和取消运行；
- 从持久化 checkpoint 恢复同一个 Run；
- 使用 `idempotency_key` 防止重复创建；
- 发布新增的 `RunEvent`；
- 通过 `CallbackManager` 向进程内订阅者发布同一份 `RunEvent`；
- 流式运行发布 `model_stream_chunk` 增量事件；
- `RunEvent` 记录 parent run、组件、tags、metadata、usage、错误和耗时字段；
- 将用户、租户、输入、状态和 checkpoint 一起保存。
- 可选 Run Lease，在多 Worker 环境中互斥认领 Run；
- 可选 `run_executor`（`RunExecutor` 协议）：应用接管 Agent 调用，Runtime 统一收口
  状态、事件、持久化与租约；
- 定期 heartbeat 续租，租约丢失时停止本地执行；
- 任务 Worker 使用 fencing token 校验心跳、失败和完成写入；失去租约时取消当前 handler，拒绝旧 Worker 提交结果；
- 扫描过期租约，将异常退出的 Run 标记为中断并选择是否自动恢复。
- 可选 `require_access=True` 严格模式，创建 Run 时强制绑定用户和租户，查询、恢复和取消时
  强制提供 `AccessContext`。

### Agent 模式

Core 内置五种执行模式，与 ReAct 共用 `SupportsRun` 执行协议：

- `PlanExecuteAgent`：先生成计划，再按 `depends_on` 做拓扑顺序执行；支持步骤级执行 Agent、失败步骤阻断和结果总结；
- `SupervisorAgent`：按模型路由 Worker，保留路由记录，并拒绝空指令和完全重复的路由；
- `ReflexionAgent`：执行、评审、修订，修订后会再次评审最终答案，评审分数限制为 0-10；
- `SwarmAgent`：按成员 handoff 白名单转交，决策模型可见历史 transcript，并拒绝重复移交边。
- `PlanExecuteAgent` 可通过 `max_parallel_steps` 并行执行同一依赖层的独立步骤，并通过
  `max_context_chars` 限制跨步骤上下文。
- Supervisor、Swarm 和 Plan-Execute 均限制 transcript/结果摘要长度，避免长任务超过模型上下文窗口。

高级模式的执行结果统一满足 `AgentOutput`（字符串或包含 `answer` 字段的结果对象），可通过
`answer_text()` 转换为 Runtime 需要的最终文本。高级模式本身负责编排，不自动提供独立的流式
checkpoint；应用可通过 `RunExecutor` 把编排结果交给 `AgentRuntime`，由 Runtime 统一管理 Run 终态。

## 4. 模型层

模型层通过 `ModelAdapter` 统一普通响应和流式响应。目前包含：

- OpenAI 适配器；
- Anthropic 适配器；
- Gemini 适配器；
- Ollama 适配器；
- OpenAI Compatible 接口，可用于兼容服务和部分 Qwen 部署；
- Provider 注册机制，可由上层项目增加自定义模型；
- 统一模型工厂和旧 `create_llm_provider` 兼容入口；
- 模型上下文窗口查询和 Token 使用量结构；
- 脱敏模型目录，不向前端暴露 API Key、Base URL 等秘密配置；
- `StructuredOutputSpec` 的 JSON 提取、JSON Schema 子集校验、decoder 和失败重试；
- `GovernedModelAdapter` 的按 scope 并发控制、滑动窗口请求/输入 Token 限流和调用超时；
- 连续失败熔断、恢复探测和候选 `ModelAdapter` fallback。

结构化输出使用跨 Provider 的 Prompt 约束和本地校验，因此自定义 Provider 无需实现厂商专属
JSON Schema API。当前 Schema 支持常用的类型、字段、枚举、数组、长度和数值范围规则；复杂业务
校验可放在 decoder。Token 窗口治理统计估算的输入 Token，输出 Token 要等所有 Provider 统一
暴露 usage 后才能纳入精确配额。流式调用只有在尚未输出内容时才会 fallback，避免拼接重复文本。

模型 SDK 都是可选依赖。只使用 Core 的协议、工作流或存储时，不需要安装所有模型 SDK。

## 5. Skill、工具和 MCP

Skill 层已经实现：

- 从单个目录、`skill.json` 或 Skill 根目录递归加载清单；
- 从清单内联读取 instructions，或安全读取同一 Skill 目录内的 `SKILL.md`；
- 校验必填字段、未知字段、工具名称、JSON Schema、重复名称和指令文件路径越界；
- 注册、替换、移除、查询和批量加载 Skill；
- 按名称选择要激活的 Skill，并合并其 instructions；
- 将 Skill 声明的本地 Function 或 MCP Tool 绑定到 `ToolRegistry`；
- 只生成本次激活 Skill 的模型 Tool Schema；
- 在真正注册工具前完成依赖和冲突检查，避免失败后留下部分工具；
- 禁止清单动态导入 Python，所有 Function 和 MCP 客户端必须由应用显式注入。

一个 Skill 可以只提供 instructions、只提供工具，也可以同时提供两者。Core 负责通用加载和绑定，
具体 Skill 内容、业务 Function、MCP Server 地址和允许激活的 Skill 集合仍由应用 Agent 决定。

工具系统已经实现：

- 工具名称、描述、参数 Schema 和处理函数注册；
- 重名检查和未知工具检查；
- 必填参数及基础类型校验；
- 同步和异步工具统一调用；
- 工具超时、异常包装和结构化 `ToolResult`（`error_kind` 区分参数错误、超时、审批、权限拒绝、执行失败等）；
- 非幂等工具必须提供稳定 `operation_id` 并注入支持原子 `claim()` 的 `ToolOperationStore`，恢复/重试时复用已确认结果；
- SQLite 操作认领过期后进入结果未知状态，不会自动重做外部副作用；核对后可用 `reconcile()` 写入结果；
- 多个工具调用并发执行；
- 工具定义转换为模型 Tool Calling 格式。

MCP 层已经实现通用 Client 适配，包括工具列表发现、工具调用、连接错误、调用超时和工具执行错误。
MCP 子进程默认只继承白名单系统环境变量与显式配置的 `env`，不透传父进程全部环境变量。
具体 MCP Server 地址、认证方式和允许暴露的工具仍由上层 Agent 配置。

## 6. Middleware 和 Guardrails

Middleware 可在 Agent、模型和工具执行前后介入，并返回继续、修改、重试或停止动作。
当前内置能力包括：

- 运行日志；
- 模型失败重试；
- Token 长度限制；
- 上下文压缩；
- 人工审批；
- 输入输出 Guardrails；
- 调用统计和链路追踪。

Guardrails 当前提供关键词拦截、文本长度限制、PII 脱敏和输出格式检查。
业务安全规则仍应由上层业务工作流或业务服务执行。

Callback 与 Middleware 的职责不同：Callback 只观察已经发生的生命周期事件，不能改变执行结果；
Middleware 才负责修改、重试、审批或停止。`CallbackManager` 隔离单个处理器异常，`EventSink` 则把
同一份 `RunEvent` 发送到 WebSocket、消息队列或审计系统。运行时可注入 `EventOutbox` 先落库再发布，
只有 Sink 确认成功后才标记已投递，避免消息总线短暂故障造成事件丢失。

## 7. 文档、检索和序列化

Core 已提供完整的零依赖检索边界：

- `Blob`、`Document`、`DocumentChunk` 和 `DocumentLocator` 保存内容、来源、checksum、页码和字符区间；
- `DocumentLoader`、`BlobParser` 和 `TextSplitter` 定义文档接入协议；
- `TextLoader`、`TextBlobParser` 和 `RecursiveCharacterTextSplitter` 提供纯文本基础实现；
- `Embeddings`、`Retriever`、`VectorStore` 和 `Reranker` 定义检索端口；
- `EmbeddingRetriever` 组合 Embedding 与 VectorStore；
- `InMemoryVectorStore` 支持余弦相似度、namespace、metadata filter 及用户/租户隔离；
- `ChromaVectorStore` 提供开发环境本地持久化，并把同步客户端调用移出异步事件循环；
- `FaissVectorStore` 提供显式选择的单机本地索引与持久化；
- `PgVectorStore` 提供固定维度表、JSONB metadata 过滤、余弦 HNSW 索引及生产权限过滤；
- `QdrantVectorStore` 支持本地或服务端部署，按 namespace 和访问范围过滤；
- `create_vector_store` 默认按测试/开发/生产选择 Memory、Chroma、pgvector，并允许显式覆盖；
- `KeywordRetriever` 提供小型静态语料和测试用关键词检索。

`SerializerRegistry` 使用 `{type, schema_version, payload}` 信封，只恢复显式注册的类型并支持逐版本
迁移。默认支持 Document、Blob、Message、RunContext、RunEvent、ApprovalRecord、ToolResult 和
AccessContext。Core 不使用 pickle，也不会
根据输入中的 Python 类路径动态导入代码。

Chroma、FAISS、pgvector 和 Qdrant 通过 optional extras 安装，基础安装不依赖它们。仓库中的独立
`zero-agent-core-mineru` 扩展包实现 `DocumentLoader` 和 `BlobParser`，调用自托管
`/file_parse` 并保留页码、block id、区块类型、来源 checksum 和解析器版本。OpenAI/Gemini
Embedding 由独立 `zero-agent-core-embeddings` 扩展包实现，并与 Ollama 共用批处理、并发、
重试、超时和维度校验。Milvus 和通用 OCR 尚未提供具体适配器。MinerU 模型、
OCR 运行时和服务部署不属于 Core。

## 8. 上下文、会话和记忆

Core 将几类状态分开保存：

| 状态 | 作用 |
| --- | --- |
| Session | 保存完整的多轮消息历史 |
| Context | 保存当前 Thread 跨轮使用的结构化上下文和业务引用 |
| Memory | 保存跨 Session 检索的记忆记录、来源、TTL、版本和 metadata |
| RunContext | 保存一次运行的状态、事件、迭代次数、审批和 checkpoint |
| Checkpoint | 保存 Agent Loop 或工作流可恢复的执行位置 |
| WorkflowExecution | 保存工作流执行实例、状态、输入输出和版本 |

Session Store 在调用方传入 `AccessContext` 时，会在首次写入时绑定 Thread 所有者，之后按用户和
租户校验读取、计数、删除和列表操作。同租户管理员可以访问租户内会话；未传身份的旧调用路径继续
保持兼容，便于现有 Agent 分阶段迁移。Session Store 和 Context Store 都支持
`require_access=True`；启用后，遗漏身份或访问未绑定所有者的历史数据会直接失败。

`MemoryStore` 提供独立于 Thread 的长期记忆端口，并包含内存、SQLite 和 PostgreSQL 实现。
它支持 namespace、关键词检索、metadata 过滤、来源、TTL、版本冲突检测以及用户/租户隔离。
外部知识文档通过独立的 `Retriever` 和 `VectorStore` 处理；需要把长期记忆接入统一检索时，可以
实现 `MemoryRetriever` 适配器，而不是混合两类存储语义。

上下文压缩支持：

- 粗略 Token 估算和压缩阈值；
- 在合法消息边界切分，避免留下孤立的 tool 消息；
- 生成结构化历史摘要；
- 合并之前的摘要，避免每次从头摘要；
- 保留最近对话并重建消息历史；
- 裁剪过大的工具返回值；
- 将完整工具结果写入 `SpillStore`，再通过 spill 工具按需读取；
- 识别模型上下文溢出异常并进行一次压缩恢复。

## 9. Checkpoint 和工作流

`create_checkpointer` 默认按测试/开发/生产选择 Memory、SQLite、PostgreSQL，也可显式指定后端；
生产环境必须配置 `postgres_url`。`TimeTravelCheckpointer` 提供文件持久化的版本历史、指定版本读取、持久化回滚
指针、整条 thread 删除和时间旅行能力，并提供 `max_versions_per_thread`（默认 100）版本
容量上限：追加超过上限时淘汰最旧版本并同步收缩持久化文件，当前指针指向被淘汰版本时前移到
其继任版本。文件写入使用同目录临时文件、`fsync` 和原子替换；thread_id 映射到文件名时
经过严格清洗和可逆转义，避免不同会话互相覆盖。

通用工作流不依赖外部编排框架，支持：

- 同步或异步节点；
- 固定边和异步条件边；
- 字典状态增量合并；
- `START`、`END` 生命周期；
- 最大执行步数保护；
- 节点和路由异常统一包装；
- 节点级 timeout、异常范围、最大尝试次数和指数退避；
- 启用重试时强制声明 `idempotent=True`；
- `NodeExecutionContext` 向外部副作用提供稳定幂等键；
- `WorkflowPause` 主动中断；
- 节点执行前持久化 `workflow_step_pending`，完成后保存状态和下一节点；
- `DurableWorkflowRunner` 在节点边界保存状态和下一节点；
- 节点副作用可使用 `WorkflowIdempotencyStore` 按 execution/node/参数指纹去重；
- retryable 节点失败可进入 `waiting_retry`，最多执行 `max_retries` 次退避；
- 节点 pending/complete/retry/失败事件可写入独立的 `SessionEventStore`；
- Workflow Store 使用版本检查和条件更新拒绝并发覆盖；
- 进程重启后从最后保存的下一节点恢复，避免重复执行已经完成的节点；
- 默认在失败后重新抛出异常，也可设置 `raise_on_failure=False` 返回已经持久化的失败执行实例；
- `describe()` 输出结构化图定义，`to_mermaid()` 导出 Mermaid 流程图。

工作流定义由上层项目编写，工作流执行实例可通过 `WorkflowExecutionStore` 持久化。

### Multi-Agent 扩展包

独立 `zero-agent-core-multi-agent` 扩展包实现：

- `AgentInvoker` 统一子 Agent 调用协议，`RuntimeAgentInvoker` 可直接包装现有 `AgentRuntime`；
- `AgentRegistry` 管理能力、别名、优先级、角色要求和每个 Agent 的并发上限；
- `CapabilityRouter` 做确定性路由，`ModelAgentRouter` 在权限过滤后的候选中做结构化模型选择；
- `SupervisorAgent` 执行 handoff 链，记录 task/run 父子关系、lineage、调用结果和统一 `RunEvent`；
- handoff、Agent 调用、同一 Agent 访问、超时、重试、并行数、Token 和费用预算；
- `WorkflowCoordinationStore` 复用 Memory/SQLite/PostgreSQL Workflow Store 保存每个 Agent 边界；
- 可选 `RunLeaseStore` 提供多 Worker 认领、心跳和失租中断；
- `run_sequence()`、`run_parallel()`、取消以及 interrupted/进程重启后的显式恢复。

扩展包不包含业务角色、业务 Agent 实现或自动生成 Agent。应用决定注册哪些 Agent、共享哪些上下文
以及 handoff 的业务条件。

## 10. HITL 人工审批

Core 提供两层审批能力：

- `ApprovalQueue`：创建审批请求并等待外部提交批准或拒绝结果；
- `HumanInTheLoopMiddleware`：在指定工具执行前触发审批。

审批状态、请求参数、用户、租户、创建时间和过期时间可写入 Runtime Store。
等待端会轮询持久化状态，因此另一个进程提交的审批结果也能被当前执行感知；审批服务重启后仍可
按审批 ID 加载并处理原请求。
批准、拒绝和过期都通过 `pending -> terminal` 条件状态转换提交；deadline 到期时不会覆盖已经由
其他进程提交的批准或拒绝结果。条件状态转换由内置 Memory/SQLite/PostgreSQL Store 原子实现；
未实现 `transition_approval` 的外部 Store 会退化为非原子的读取-检查-写入，生产环境应升级实现。
`ApprovalQueue(require_access=True)` 会要求审批创建时绑定用户和租户，并要求查询、批准和拒绝操作
携带 `AccessContext`。`DurableWorkflowRunner` 也提供相同的严格模式。
Web 弹窗、消息通知和审批人选择属于上层应用职责。

## 11. 存储和并发

| 存储对象 | 内存 | SQLite | PostgreSQL |
| --- | :---: | :---: | :---: |
| Session 消息历史 | 支持 | 支持 | 支持 |
| Context 结构化记忆 | 支持 | 支持 | 支持 |
| 跨会话长期记忆 | 支持 | 支持 | 支持 |
| Run、事件和审批 | 支持 | 支持 | 支持 |
| 模型选择 | 支持 | 支持 | 支持 |
| 工作流执行实例 | 支持 | 支持 | 支持 |
| Multi-Agent 协调实例 | 支持 | 支持 | 支持 |
| Run Worker 租约 | 支持 | 支持 | 支持 |

推荐用途：内存用于单元测试和临时运行，SQLite 用于本地开发，PostgreSQL 用于生产环境。
SQLite 实现保持"每操作开新连接"的简单模型，但所有 async 方法统一经 `asyncio.to_thread`
放入线程池执行，连接统一使用 `timeout=30.0` 并开启 WAL（`storage/_sqlite_utils.py` 共享
连接规范），SQLite 锁等待不会冻结事件循环。
Runtime Store 已包含版本号、乐观并发冲突、幂等键、Thread 所属用户/租户和陈旧 Run 标记能力。
Workflow Store 同样使用版本号和条件更新拒绝执行实例的并发覆盖。
`RunLeaseStore` 额外提供 Worker 认领、续租、释放和过期扫描；任务 Store 以 fencing token 保护旧
Worker 的迟到写入，过期回收按批次原子限量，便于接入独立任务队列或 Worker 服务。

`AgentRuntime` 支持 `max_event_history` 限制内存与持久化 Run 事件历史，`RetryingEventSink` 提供
事件发布超时、指数退避和有限重试；`CallbackManager` 支持单个 handler 超时，订阅者故障不会拖垮主流程。

## 12. ACP 协议

ACP 模块提供通用 JSON-RPC/stdio 服务端，已经支持：

- `initialize`；
- `session/new`；
- 可选 `session/load`；
- `session/prompt`；
- `session/cancel`；
- `session/update` 流式通知；
- `session/request_permission` 双向审批请求，兼容平铺和嵌套的 `outcome` 响应；
- 用户消息、Agent 文本、思考过程、工具开始和工具结束更新；
- Backend 提供相同的 `toolCallId` 时，客户端可关联并发工具的开始和结束事件；
- 可选 `replay_session()` 历史回放接口，供声明 `loadSession=true` 的后端恢复会话。

Core 只定义 `AcpBackend` 端口和协议服务端。具体 Agent 负责把自己的 Runtime、会话和审批机制
适配到该端口；需要恢复历史消息的 Backend 同时实现可选的 `AcpSessionReplayer`。

## 13. 可观测性和错误体系

可观测性模块记录模型调用、工具调用、耗时、成功失败、Thread 汇总和 Agent 汇总。
同一个中间件实例可被多个异步会话并发复用，调用计时和 span 使用 `ContextVar` 隔离，
`thread_id` 优先读取当前 `MiddlewareContext.metadata`，
并提供可选 OpenTelemetry 初始化入口。

统一错误体系覆盖配置、模型调用、限流、超时、模型不可用、输出校验、工具执行、MCP、
Checkpoint、状态机和 Middleware。上层 API 可以据此统一映射 HTTP 或协议错误。

## 14. 新 Agent 需要提供的内容

基于 Core 创建一个新 Agent 时，上层项目通常只需要提供：

1. 系统提示词和业务 Prompt；
2. 业务 Skill、Function、MCP 配置和允许激活的 Skill/工具范围；
3. 确定性业务工作流或业务编排器；
4. 业务数据模型、权限规则和外部服务客户端；
5. HTTP、SSE、WebSocket、CLI 或其他应用入口；
6. 前端页面和业务交互。

## 14.5 任务编排（tasks）

### 模块位置

`agent_core/tasks/`

### 对外边界

提供持久化任务队列、Worker 消费循环、重试调度与死信对账。
不绑定任何具体消息中间件（Memory / RabbitMQ 双实现）。
上层 Agent 只需注册业务 handler 和提供配置对象。

### 核心类

| 类 | 说明 |
|---|---|
| `TaskEnvelope` | 任务信封（task_id / intent / payload / retry_count / attempt_id） |
| `AgentTask` | 持久化任务视图（status / lease_expires_at / next_retry_at） |
| `AgentTaskStore` | 任务存储协议（Memory / SQLite / PostgreSQL 三实现） |
| `TaskQueue` | 队列协议（Memory / RabbitMQ 双实现） |
| `AgentTaskWorker` | Worker 消费循环（心跳 / 租约 / 超时 / 并发控制） |
| `AgentTaskRetryScheduler` | 重试调度器（将到期任务重新入队） |
| `make_task_router` | intent → handler 路由器 |

### 使用场景

- Agent 需要执行长时间任务（工作流、批量处理）
- 需要服务重启后恢复任务
- 需要失败重试和死信兜底
- 需要多实例并发消费

### 是否影响既有依赖方向

不影响。`tasks/` 只依赖 `agent_core.storage`（SQLite 工具）和 `agent_core.access`（身份重建）。

## 15. 当前不属于 Core 的能力

以下内容应留在具体 Agent 项目中：

- 特定领域的地图、IoT 或外部系统控制；
- MinerU/OCR 服务部署、云文档源、模型 Embedding SDK 和向量数据库部署运维；
- 业务规则、业务流程和业务数据模型；
- HTTP/SSE/WebSocket 路由和前端页面；
- 业务数据库表和业务 DTO；
- Agent 品牌、页面文案和部署端口；
- 业务特有的工作流节点。
- 具体 Agent 团队、角色说明、业务路由规则和允许共享的上下文。

这个边界保证 `agent-core` 可以被任何新 Agent 项目直接依赖。


## 2026-10-19 新增：6 项 ⚠️ 中间件增强

| 能力 | agent-core 模块 | vanilla 接线 | 环境变量 |
|---|---|---|---|
| 并行工具策略 | `middleware/parallel_policy.py` | `api/deps.py` → `ReActAgent(parallel_policy=...)` | `AGENT_PARALLEL_*` |
| 资源级 RBAC | `middleware/resource_rbac.py` | `api/deps.py` 装配 + `api/chat.py` 身份注入 | `AGENT_RESOURCE_RBAC_*` |
| 全链路追踪 | `middleware/tracing.py` | `api/app.py` `HttpTraceMiddleware` | `AGENT_TRACING_ENABLED` |
| 记忆衰减 | `middleware/memory_decay.py` | `api/deps.py` `get_memory_decay_service()` + lifespan prune | `AGENT_MEMORY_DECAY_*` |
| 数据轮转 | `middleware/retention.py` | `api/deps.py` `get_retention_sweeper()` + lifespan sweep | `AGENT_RETENTION_*` |
| 健康聚合 | `observability/health.py` | `api/deps.py` `get_health_registry()` → `/health/deps` | `AGENT_HEALTH_TIMEOUT_SECONDS` |

## 2026-10-19 新增：4 项 ❌ 中间件补全

| 能力 | agent-core 模块 | vanilla 接线 | 环境变量 |
|---|---|---|---|
| Secrets 密钥管理 | `middleware/secrets.py` | `api/deps.py` `get_secrets_provider()` | `AGENT_SECRETS_*` |
| A2A 多 Agent 通信 | `middleware/a2a.py` | `api/deps.py` A2A 装配 | `AGENT_A2A_*` |
| Agent Self-Check | `middleware/self_check.py` | `api/deps.py` SelfCheckMiddleware | `AGENT_SELF_CHECK_*` |
| 蓝绿/灰度发布 | `middleware/canary.py` | `api/app.py` `HttpCanaryMiddleware` | `AGENT_CANARY_*` |


## 2026-10-20 新增：轻量知识图谱内核

| 能力 | agent-core 模块 | vanilla 接线 | 说明 |
|---|---|---|---|
| 通用图谱存储 | ports/knowledge_graph.py、storage/knowledge_graph.py | core/knowledge_graph_service.py | 提供 GraphEntity、GraphRelation、KnowledgeGraphStore 协议与 InMemory / SQLite / PostgreSQL 实现；不引入 Neo4j，业务实体类型和关系投影仍留在应用层。 |

## 2026-10-26 文档增量同步

本节补齐 2026-10-22 之后已经进入 Core 但未及时写入文档的能力。

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 工具注册冲突治理 | `tools/registry.py`、`tools/config.py` | 支持显式覆盖工具注册；重复注册时可按策略处理，避免隐式吞掉或崩溃 |
| MCP 工具描述覆盖 | `tools/mcp.py`、`tools/config.py` | 支持 `descriptions_override`，在接入外部 MCP 时用稳定业务文案覆盖原始工具描述 |
| MCP 工具发现策略 | `tools/discovery.py`、`tools/config.py` | 支持多种接入模式与自动注册；可按配置启用/禁用发现策略 |
| MCP 客户端重连回调 | `mcp/client.py` | 连接状态变化、工具集刷新与错误标记支持生命周期回调 |
| Admin 动态注入 | `runtime/registry.py`、`api/deps.py` 接线 | 上层 Admin 面板可运行时注入 Skill / MCP 工具，Core 负责通用注册与冲突边界 |
| Admin 状态持久化多后端 | `storage/admin.py` | 支持多后端持久化 Admin / MCP / Skill 运行状态 |
| 可恢复运行存储协议 | `ports/runtime.py`、`storage/runtime.py` | 补充可恢复 Run 存储协议与状态机；Run 状态流转可由上层接入恢复服务 |
| 运行时上下文窗口查询 | `runtime/context.py`、`model/profile.py` | 增加官方 profile 层与进程内缓存，降低重复查询 |
| 压缩摘要持久化 | `compaction/` | 支持跨轮复用压缩摘要，避免每轮重新生成 |
| 压缩熔断与自适应上限 | `compaction/` | 增加摘要熔断与自适应 token 限制，压缩失败不再拖垮主流程 |
| HITL 审批跨进程合并 | `hitl/core.py` | 审批列表支持跨进程合并查询；Core 继续保持通用状态语义 |
| HITL 模块拆分 | `hitl/` | `core.py` 按职责拆分，审批队列、状态机与存储职责更清晰 |
| 中间件优先级与超时 | `middleware/` | 各中间件支持声明式优先级和超时设置，便于稳定排序与慢路径隔离 |
| 向量存储适配器工厂 | `retrieval/factory.py` | 增加多向量存储适配器工厂，可显式选择 Qdrant |
| Qdrant 适配器 | `retrieval/qdrant.py` | Core 内置可选适配器，支持 namespace、访问范围和 metadata 过滤 |
| 审批审计与保留清理 | `hitl/`、`middleware/retention.py` | 审批事件可进入审计流并接入 TTL / Retention 清理，双端语义保持一致 |

> 说明：这些能力仍未改变 Core 的分层边界。HTTP Admin、业务实体投影和具体部署配置仍属于上层 Agent。



## 2026-10-30 协议演进钩子

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 协议版本 | `protocol/runtime.py` | `RunEvent` / `RunContext` 增加 `schema_version`，旧数据恢复时默认回填 `1`，为后续协议迁移留出版本钩子 |
| 运行时状态白名单 | `protocol/runtime.py` | 新增 `RUN_STATUSES` / `APPROVAL_STATUSES`；构造 `RunContext` / `ApprovalRecord` 时校验非法状态，坏数据更早暴露 |
| 协议总览文档 | `docs/reference/protocol-overview.md` | 汇总 protocol 数据契约、生命周期、序列化边界和演进钩子 |


## 2026-10-30 ports 契约增强

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 工作流执行结构化协议 | `ports/storage.py` | `WorkflowStore` 从 `Any` 收紧为 `WorkflowExecutionData`，`ports` 不反向依赖具体存储实现 |
| 模型选择乐观锁 | `ports/model_selection.py`、`storage/model_selection.py` | `save()` 支持 `expected_version`；不传保持旧行为，传版本时冲突抛 `ModelSelectionConcurrencyError` |
| 配置变更取消订阅 | `ports/platform.py`、`middleware/dynamic_config.py` | `ConfigCenter.on_change()` 返回取消订阅函数；Core 与双端 Apollo 适配器行为一致 |
| 审批状态静态别名 | `protocol/runtime.py`、`ports/storage.py`、`storage/runtime.py` | 新增 `ApprovalStatus` Literal，审批条件转换不再散落裸字符串 |
| 图谱返回值统一 | `ports/knowledge_graph.py`、`storage/knowledge_graph.py` | `KnowledgeGraphStore` 统一返回 `GraphEntity` / `GraphRelation` / `GraphSubgraph`；上层 API 可自行序列化为 dict |


## 2026-11-02 serialization 增强

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 序列化白名单扩展 | serialization/registry.py、ports/knowledge_graph.py、ports/model_selection.py | 新增 GraphEntity / GraphRelation / GraphSubgraph / ModelSelection / AlertPayload / DeadLetterRecord 默认 codec；图谱与模型选择对象补 rom_dict() |
| Blob checksum 严格校验 | serialization/registry.py | 反序列化时校验 sha256 checksum，缺失或不匹配拒绝恢复，防数据篡改 |
| AccessContext 严格校验 | serialization/registry.py | user_id / tenant_id 必须非空字符串，roles 必须是可迭代非空集合，不再静默降级 |
| envelope schema 语义澄清 | serialization/registry.py | docstring 区分信封序列化格式版本与协议对象内部 schema_version |
| 序列化参考文档 | docs/reference/serialization-overview.md | 新增设计原则、白名单、迁移规则、codec 新增指南 |

## 2026-11-03 运行时与工作流可靠性修复

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 存储生命周期钩子 | `storage/bundle.py` | 正确调用并等待各存储的 `initialize()` / `close()`。 |
| 工作流错误与幂等收口 | `workflow/state_machine.py`、`workflow/durable.py` | 保留节点 `retryable` 标记；检测跨执行实例的幂等键占用，并拒绝 checkpoint 未推进时重复执行已完成节点。 |
| 流式 Run 幂等 | `runtime/service.py` | 流式入口在创建 Run 前查询幂等键，重复请求明确返回并发冲突。 |
| HITL Run 状态 | `middleware/base.py`、`hitl/middleware.py`、`runtime/react.py` | 审批等待期间持久化 `waiting_approval` 和 `pending_approval`，决定后恢复 `running`。 |
| 工具并发治理 | `tools/executor.py` | 单个调用、批量调用和 ReAct 主路径统一经过同一并发限制。 |
| Runtime 存储幂等一致性 | `storage/runtime/memory.py`、`storage/runtime/sqlite.py` | Memory、SQLite、PostgreSQL 对重复作用域幂等键统一抛出 `RuntimeConcurrencyError`。 |
| Memory 任务队列并发 | `tasks/queue.py`、`tasks/worker.py` | Memory 队列支持配置消费并发度，Worker 会注入自身并发配置，开发环境行为与 RabbitMQ 对齐。 |
| 契约清理 | `ports/knowledge_graph.py`、`retrieval/core.py` | 图谱端口返回 `GraphSubgraph`，移除重复 `Retriever` 协议定义。 |

模块边界、依赖方向和业务投影规则未改变。

## 2026-11-03 Agent 高级模式统一协议

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 高级模式结果协议 | `runtime/modes.py`、`runtime/service.py` | 新增 `AgentOutput`、`SupportsAnswer` 和 `answer_text()`；高级模式结果可安全嵌套，`RunExecutor` 会统一归一化最终文本。 |
| Plan-Execute 依赖执行 | `runtime/plan_execute.py` | 校验重复 ID、未知依赖和循环依赖，按依赖顺序执行，支持按 `agent` 选择执行器，并阻断失败步骤的下游依赖。 |
| Supervisor 防重复路由 | `runtime/supervisor.py` | 路由和总结阶段携带 memory context；空指令和完全重复路由会被拒绝。 |
| Reflexion 最终复审 | `runtime/reflexion.py` | 修订结果会再次接受 Critic 评审，score 严格限制在 0-10，并补齐记忆上下文。 |
| Swarm 历史与循环保护 | `runtime/swarm.py` | handoff 决策可见历史 transcript 和 memory context，重复移交边会被拒绝。 |

高级模式仍是通用编排层；流式输出和子步骤 checkpoint 由应用通过 `RunExecutor` 与 `AgentRuntime` 组合接入。

## 2026-11-04 可靠投递与副作用去重

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 稳定工具操作号 | `protocol/runtime.py`、`tools/executor.py`、`runtime/react.py` | ReAct 以 `run_id + tool_call_id` 生成稳定 `operation_id`；非幂等工具缺少操作号时拒绝执行。 |
| 工具结果去重 | `ports/storage.py`、`storage/outbox.py` | `ToolOperationStore` 提供 Memory/SQLite 实现；同一操作号和参数复用已确认结果，参数漂移会失败。SQLite 过期认领转为 `uncertain`，需核对并调用 `reconcile()`；旧执行者不得覆盖终态。 |
| 事件 Outbox | `ports/storage.py`、`storage/outbox.py`、`runtime/service.py` | Run 事件先进入 Outbox，Sink 成功后确认；失败事件保留待后续重试，支持 Memory/SQLite。 |
| PostgreSQL 任务迁移锁 | `tasks/postgres.py` | 任务表 DDL 与 fencing token 迁移使用事务 advisory lock 和 schema version，避免多 Worker 同时启动竞态。 |

## 2026-11-08 知识图谱持久化与 GraphRAG 上下文

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 多后端图谱存储 | `storage/knowledge_graph.py` | `KnowledgeGraphStore` 新增 `SqliteKnowledgeGraphStore` 与 `PostgresKnowledgeGraphStore`；`create_knowledge_graph_store()` 按 test / development / production 选择内存、SQLite 或 PostgreSQL。 |
| 词面实体检索 | `ports/knowledge_graph.py` | 协议新增 `search_entities(query, limit, tenant_id)`；按实体 ID、值与展示名做双向包含匹配（实体可出现在整句输入中），并严格按租户隔离，供上层 GraphRAG 前置检索。 |
| 受控子图上下文 | `ports/knowledge_graph.py` | 继续以 `GraphSubgraph` + 跳数/方向/类型/数量上限约束查询；Core 不提供自由图查询，也不引入图数据库。 |

> 说明：`/graph/context`、业务实体关系和文本化上下文仍由上层 Agent 组装；Core 只提供通用存储与检索契约。


## 2026-11-09 MCP 结构化错误透传

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| MCP 错误结构化内容 | `mcp/errors.py`、`mcp/client.py` | `McpToolError` 增加 `structured_content`；`isError=true` 时仍保留服务端结构化输出，供上层业务按需消费（如地理编码候选），而不是只看到错误文本。 |

## 2026-11-25 存档发现与受限检索

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 通用存档契约 | `ports/spill.py` | `SpillScope` 绑定租户、用户、线程；`SpillMetadata` 保存宿主投影的实体类别、主题、别名和摘要；`SpillArchiveStore` 提供正文回读、分页目录和文本/实体键/分类检索。访问范围由宿主绑定，模型工具不接受归属参数。 |
| 默认存储与索引 | `storage/spill.py` | 有界进程内 LRU；目录记录创建时间、来源、调用、查询、预览及有界发现元数据；实体键倒排索引和元数据随淘汰、清空一同删除。实体键与元数据提取器由上层注入，Core 不识别业务字段；元数据投影失败仍保存原文。`compaction/spill.py` 保留旧导入入口。 |
| 存档工具 | `compaction/spill_tool.py` | `read_spilled_content`、`list_spill_archives`、`search_spill_archives`；`query` 同时搜索正文与发现元数据/原查询；`entity_key` 精确查询；`entity_type`、`topic`、`alias`、`source` 完整匹配并取交集。`match_fields` 区分正文与元数据命中，工具返回不超过 8192 字符并保留分页。 |
| 模型上下文接线 | `compaction/spill_middleware.py`、`compaction/pruner.py` | 工具正文瘦身保留调用配对，目录在每次模型请求前重新生成；回读工具结果不递归存档。访问隔离覆盖正文、目录和索引。 |

适用于旧工具结果提示已被压缩、需要重新定位原文的场景。内存兼容入口不持久化；宿主可选择下述 SQLite 实现。历史快照不解释为当前事实；访问绑定、实体投影和应用模型接线由宿主负责。依赖方向保持上层应用 → 通用端口/默认存储，Core 不引入业务或 Web 框架依赖。

## 2026-11-25 存档可靠性修复

| 能力 | 模块位置 | 说明 |
| --- | --- | --- |
| 持久存档 | `storage/spill_sqlite.py` | `SqliteSpillStore` 实现既有存档契约，正文、归属、实体键与发现元数据事务提交后才发布 ID；新进程可继续回读与检索；目录仅加载分页预览。容量满时拒绝新增，不自动淘汰旧引用；同一非空调用 ID、来源、查询和正文的重放复用已提交记录。数据库路径与业务投影由宿主注入，Core 不读取项目配置。 |
| 保存失败保留原文 | `compaction/pruner.py` | 已配置存档时，容量拒收或存储异常均保留完整工具正文，整体摘要和原有预算机制独立执行。未配置存档的传统裁剪路径保持兼容。 |
| 不可用错误区分 | `compaction/spill_tool.py` | 存储故障时跳过本轮目录注入，显式检索返回“存档存储暂不可用”；不将暂时故障解释为原文不存在。默认单条与总量上限仍有界，显式清空会级联删除索引。 |
