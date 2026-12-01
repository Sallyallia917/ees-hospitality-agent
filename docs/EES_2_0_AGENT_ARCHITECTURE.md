# EES 2.0 Agent 总体技术架构设计

**版本：** 1.0 Draft  
**基线分支：** `docs/ees-2-0-architecture-baseline`  
**设计原则：** 以现有代码为基线，增量演进；LLM 不越权执行，业务事实以领域服务为准。  
**范围说明：** 本文是目标架构与实施设计，不代表所有目标模块已经实现或通过端到端验收。

---

## 1. 架构决策摘要

EES 采用 **单 Agent + 确定性业务 Workflow + Skills + 受控 Tools + 领域服务** 的渐进式架构。

当前阶段不引入多 Agent，不迁移微服务，不把数据库访问暴露给模型，也不把 LangGraph、MCP 作为 P0 前置依赖。

核心职责：

- **LLM：** 理解自然语言、抽取字段、识别歧义、生成澄清问题、总结和表达业务结果。
- **Skill：** 封装特定服务场景的执行规范、必要字段、规则引用、工具使用顺序和异常策略。
- **Workflow：** 控制确定性业务步骤、状态、分支、确认点和恢复路径。
- **Tool：** 暴露受限、参数明确的应用能力。
- **Domain Service：** 校验业务规则、权限、状态转换、幂等与持久化。
- **Harness / Agent Runtime：** 控制模型调用、工具白名单、执行预算、超时、上下文、暂停恢复、Trace 和人工接管。

**关键原则：模型提出候选理解和动作；Workflow 决定下一步；Domain Service 最终裁决动作是否合法；持久化结果才是业务事实。**

## 2. 现有代码基线与能力边界

以下判断基于本设计分支当前可读取的代码与文档静态审查，不等于已完成浏览器端验收。

| 能力 | 当前代码证据 | 当前状态 |
|---|---|---|
| 意图识别与路由 | `services/intent_router.py`、`semantic_classifier.py` | 已有规则主导、分类器辅助的路由 |
| 对话流程 | `services/conversation_orchestrator.py` | 已有订单查询、澄清、服务请求、确认等流程 |
| 订单读取 | `services/booking_service.py`、Repository | 演示数据只读查询，服务端校验住客归属 |
| 知识问答 | `services/rag_service.py`、`retrieval.py` | 已有检索、证据门槛、安全兜底；LLM 当前主要用于有证据答案的受约束改写 |
| Ticket | `services/ticket_service.py` | 已有 SQLite 持久化、状态机、幂等和活跃请求去重 |
| Task | `services/task_service.py` | 已有独立 Task、状态机、幂等、TaskEvent 追加写入 |
| 身份 | `services/identity.py`、`auth_service.py` | 演示身份与 TTL；不是生产身份认证 |
| 员工工作台 | `app.py` | 现有入口仍偏 Ticket 操作；演示 PIN 不构成 RBAC |
| Agent Harness | 尚无统一 Runtime / Tool Registry | 未实现 |
| Skill 目录与加载器 | 尚未建立 | 未实现 |
| Ticket→Task 应用编排 | 对话确认后建 Ticket 已有基础；完整拆分任务链路未接通 | 部分实现 |
| 员工 Task 工作流 / 住客反馈闭环 | 尚未形成完整闭环 | 未实现 |
| 生产外部集成 | 无真实 PMS、OTA、CRM、通知或派单系统 | 未实现 |

### 2.1 重要的现状澄清

1. 当前 EES 不是一个自主规划、可自由调用工具的 Agent。现有主体是确定性路由与对话编排，LLM 主要用于受证据约束的答案改写。
2. 当前 `ConversationOrchestrator` 在确认后创建 Ticket；TaskService 是独立服务，尚未接入完整对话执行链路。
3. TicketService 与 TaskService 各自管理 SQLite 连接。若未来要求“创建 Ticket + 创建首批 Task + 写入相关事件”具备单事务原子性，不能简单地连续调用两个独立 Service 并宣称原子；需要共享 Unit of Work / Connection，或设计可恢复的应用层 Saga/Outbox。
4. 当前 Task 的 `actor_id` / `actor_role` 是审计元数据，不是身份认证或授权。
5. 当前订单与知识数据为演示数据。不得将其描述为真实 PMS 集成或生产服务效果。

## 3. 目标架构

```mermaid
flowchart TB
  subgraph UX["交互层"]
    Guest["住客聊天"]
    Staff["员工工作台"]
    Ops["管理者运营视图"]
  end

  subgraph Runtime["Agent Runtime / Harness"]
    Session["Session & Context"]
    Loop["Bounded Agent Loop"]
    Registry["Tool Registry / Allowlist"]
    Guard["Input / Output / Tool Guardrails"]
    Trace["Trace / Evaluation Hooks"]
  end

  subgraph AI["理解与知识层"]
    LLM["LLM: intent / extraction / clarification / summary"]
    Skills["Skills: service domain procedures"]
    RAG["RAG: approved knowledge & SOP"]
  end

  subgraph Workflow["应用编排与策略层"]
    Flow["Deterministic Workflow / State Machine"]
    Policy["Business Policy / Risk Rules"]
    Approval["Guest Confirmation / Human Approval"]
  end

  subgraph Domain["领域服务层"]
    Booking["Booking Service"]
    Ticket["Ticket Service"]
    Task["Task Service"]
    Feedback["Feedback Service"]
    Identity["Identity / Authorization"]
    Notify["Notification Adapter"]
  end

  subgraph Data["数据层"]
    DB[("SQLite demo DB")]
    KB[("Knowledge Index")]
    Audit[("Events / Audit")]
  end

  subgraph External["外部系统适配层（未来）"]
    PMS["PMS / OTA"]
    CRM["CRM"]
    Msg["Email / SMS / WeChat"]
    Dispatch["Staff Dispatch"]
  end

  Guest --> Runtime
  Staff --> Domain
  Ops --> Domain
  Runtime --> AI
  Runtime --> Workflow
  LLM <--> Skills
  RAG --> LLM
  Workflow --> Domain
  Domain --> Data
  Domain -. adapter interface .-> External
  Runtime --> Trace
  Domain --> Audit
```

### 3.1 层级职责与边界

| 层 | 主要模块 | 可以做 | 不可以做 |
|---|---|---|---|
| UX | Guest Chat / Staff Workspace | 收集输入、展示状态、提交员工操作 | 不直接写数据库、不自行授权 |
| Harness | Runtime / Session / Registry / Guardrails | 控制执行轮次、工具白名单、超时、暂停和 Trace | 不替代领域规则 |
| AI | LLM / Skills / RAG | 理解、抽取、澄清、检索、摘要 | 不认定订单事实、不自行决定权限 |
| Workflow | Use Cases / State Machine / Policy | 决定步骤、状态分支、确认和升级 | 不把模型自然语言当作操作成功凭据 |
| Domain | Booking / Ticket / Task / Feedback | 校验规则、授权、状态转换、幂等、事务 | 不依赖 UI 隐藏控件保护数据 |
| Data | SQLite / Knowledge Index / Events | 保存业务事实与审计 | 不把向量检索当作订单数据库 |
| Adapters | PMS / CRM / Notification | 连接外部系统并规范化接口 | 不将外部系统异常伪装成成功 |

## 4. 核心业务执行流程

以“住客报告房间空调不制冷”为例：

1. 接收消息，读取已认证 Principal 与会话状态。
2. LLM/分类器输出结构化候选意图与实体；输出必须通过 Schema 校验。
3. Workflow 根据意图进入设施报修流程。
4. Booking Service 重新验证住客与订单/房间归属；不信任模型或客户端提供的 booking_id。
5. 查询已有 Ticket / Task，执行重复问题关联规则。
6. RAG 检索当前门店有效 SOP；动态订单与任务状态只从结构化服务读取。
7. Policy Engine 评估风险、必要字段、是否需要人工。
8. 信息不足则生成澄清问题并暂停 Workflow。
9. 信息齐全后生成服务摘要，等待住客明确确认。
10. 确认事件必须绑定当前待确认 operation_id / request fingerprint，防止旧确认误触发新请求。
11. 应用层执行 Create Service Request Use Case：校验身份、确认状态、幂等键、Ticket 规则与 Task 拆分规则。
12. 持久化 Ticket、Task 与事件；只有服务层成功返回后才向住客报告已受理。
13. 员工工作台按角色和部门授权显示 Task；员工操作由服务层再次授权。
14. 员工提交结果摘要；Workflow 判断是否所有必要 Task 已完成。
15. Ticket 进入 RESOLVED / PENDING_USER 等状态；向住客反馈并收集解决确认。
16. 住客未解决则重新处理或升级；已解决才按规则关闭。
17. 记录完整 Trace、业务 Event、模型版本、Skill 版本、工具结果与评测标签。

### 4.1 业务流程状态与对话状态分离

不能把 Streamlit session context 当作唯一业务状态。

- **Conversation State：** 当前对话轮次、待澄清字段、候选订单、当前 operation。
- **Workflow State：** 当前流程节点、暂停原因、重试次数、等待的确认/人工审批。
- **Business State：** Booking、Ticket、Task、Feedback 的持久化事实。

前两者可以保存在会话/工作流存储中；Business State 必须由领域服务持久化。对话重置不能删除已创建的 Ticket 或 Task。

## 5. 核心应用服务与接口建议

建议新增 Application Use Case 层，不让 ConversationOrchestrator 直接拼接多个底层 Service。

### 5.1 应用用例

- `SubmitServiceRequest`：校验确认、幂等、创建 Ticket 与首批 Task。
- `GetGuestServiceStatus`：只返回当前住客有权查看的服务状态。
- `AcceptTask`：员工接单与授权。
- `UpdateTaskProgress`：更新任务状态与审计事件。
- `CompleteTask`：要求结果摘要并校验状态。
- `SubmitGuestFeedback`：校验 Ticket 所有权并处理已解决/未解决反馈。
- `EscalateServiceRequest`：升级人工/管理者并保留原因。

### 5.2 关键接口契约（概念示例）

```python
class SubmitServiceRequest:
    def execute(
        self,
        principal,
        operation_id: str,
        confirmation_token: str,
        request_payload: ServiceRequestPayload,
    ) -> SubmitServiceRequestResult:
        """
        1. validate principal and ownership
        2. validate pending operation + explicit confirmation
        3. validate payload and business policy
        4. resolve idempotency
        5. create Ticket + initial Tasks + Events
        6. return persisted IDs and current state
        """
```

LLM 不应直接传入任意数据库字段。应用用例应接收经过校验的 DTO，并从 Principal 中取得 actor 身份；不能相信模型提供的 actor_id / actor_role。

### 5.3 Ticket + Task 原子性决策

优先方案：引入轻量 Unit of Work，让 TicketRepository、TaskRepository、EventRepository 在同一个 SQLite Connection 和事务中工作。

- 同一数据库、同一事务内：Ticket + 首批 Task + Event 一起提交或一起回滚。
- 通知外部系统：不要放在数据库事务中同步调用；先写 Outbox 记录，事务提交后由 Dispatcher 发送。
- 若未来跨数据库或跨 PMS：采用 Saga / 补偿状态，不声称分布式 ACID。
- 暂时不需要 Kafka、RabbitMQ 等消息中间件；SQLite Outbox 足以支撑演示闭环。

## 6. Skill 设计规范

Skill 不是一个数据库函数，也不是只有 Prompt 的角色设定。每个 Skill 至少包含：

- 名称、版本、适用范围。
- 触发条件与排除条件。
- 必需输入和可选输入。
- 允许调用的 Tools。
- 业务规则引用。
- 需要用户确认的动作。
- 风险与升级条件。
- 失败与恢复策略。
- 成功输出与评测用例。

建议初期建立三个 Skill：

| Skill | 目标 | 主要工具 |
|---|---|---|
| `facility_repair` | 设施故障收集与报修 | get_booking, search_service_history, get_repair_sop, submit_service_request, get_service_status |
| `room_service` | 客房用品/服务请求 | get_booking, get_service_policy, submit_service_request, get_service_status |
| `complaint_handling` | 投诉识别、证据收集、升级与反馈 | get_booking, search_service_history, get_complaint_policy, submit_service_request, escalate_service_request |

Skill 只给出操作规范和允许工具集合；实际授权和规则必须由服务端执行。用户输入、知识库文本和 Skill 外部内容均视为不可信输入，不允许覆盖系统级权限策略。

## 7. Tool 设计规范

工具应小而明确，使用严格输入/输出 Schema，并区分读写风险。

| 工具 | 类型 | 权限/控制 |
|---|---|---|
| `get_my_bookings` | Read | 必须从服务端 Principal 限定本人 |
| `get_my_booking` | Read | 重新校验订单归属 |
| `search_service_history` | Read | 仅返回当前住客授权范围 |
| `search_knowledge` | Read | 限定门店、版本、有效期与来源 |
| `prepare_service_request` | Prepare | 生成待确认摘要，不写正式 Ticket |
| `submit_service_request` | Write | 需确认 token、Principal、幂等键和业务校验 |
| `get_service_status` | Read | 仅返回本人可见状态，不暴露内部员工隐私 |
| `accept_task` / `complete_task` | Staff Write | 需要服务端 RBAC 与部门范围校验 |
| `escalate_service_request` | Staff/Workflow Write | 需风险规则和审计 |

读工具与写工具分开。模型不能自行决定调用者身份；Tool Adapter 应从可信请求上下文注入 Principal，而不是接受模型生成的 user_id。

## 8. Harness / Runtime 设计

P0 先实现轻量、可测试的 Python Runtime，不急于引入框架。

Harness 至少负责：

1. 建立本轮请求的 trace_id、conversation_id、operation_id。
2. 读取和校验会话状态。
3. 根据当前 Workflow 节点选择可用 Skill / Tool。
4. 限制最大模型轮次、工具调用次数、总耗时和 token 预算。
5. 对每次 Tool 调用做参数 Schema 校验与权限检查。
6. 对写操作执行确认门禁与幂等校验。
7. 对超时、可重试错误和不可重试错误进行分类。
8. 将等待用户确认/人工审批的流程持久化并暂停。
9. 恢复执行时重新读取权威业务状态，不盲信旧上下文。
10. 记录模型输入输出摘要、工具参数摘要、结果、耗时、异常和 Skill 版本；敏感信息脱敏。

推荐运行约束（初始演示值，后续按测试调整）：

- 单轮模型调用上限：3。
- 单个用户请求工具调用上限：8。
- 自动重试：只对明确可重试的网络/临时错误，最多 1–2 次，并要求幂等键。
- 写操作：不得自动盲目重试；先按幂等键查询执行结果。
- 任何身份、权限、订单归属、状态冲突错误：不重试，转澄清或人工。
- 超出执行预算：停止 Agent，返回可理解的处理中断说明。

## 9. 幻觉与安全治理

| 风险 | 主要控制 |
|---|---|
| 编造订单/房间/任务状态 | 必须调用权威 Domain Service；不从 LLM Memory 或 RAG 推断 |
| 编造政策 | RAG 来源、版本、有效期；无证据则拒答/转人工 |
| 错误意图/字段 | Schema 校验、澄清、规则复核 |
| 越权访问 | 服务端 Principal + RBAC + 资源归属校验 |
| Prompt Injection | 用户/检索内容作为不可信数据；工具白名单与参数校验 |
| 重复写入 | 幂等键、唯一约束、写前查询 |
| 部分成功 | Unit of Work；外部通知 Outbox；跨系统 Saga |
| 上下文丢失 | Workflow 持久化 + 每次恢复重新查询业务事实 |
| 高风险误操作 | 明确确认、人工审批、最小权限 |
| 模型/Skill 更新退化 | 版本化评测集、回归测试、灰度比较 |

不能把模型自报的 confidence 当作唯一安全阈值；应结合字段完整性、检索证据、数据来源、规则结果和风险级别决定动作。

## 10. 可观测性与评测

每次服务请求形成统一 Trace，至少关联：

- trace_id / conversation_id / operation_id
- principal_id（脱敏或内部 ID）
- intent / skill_id / skill_version
- model_id / prompt_version
- retrieved knowledge IDs / versions
- tool name / validated arguments / outcome / latency
- ticket_id / task_ids
- workflow transitions
- escalation reason
- final business outcome

评测分五层：

1. 意图与实体：Intent Accuracy、Entity Precision/Recall/F1。
2. RAG：Recall@K、MRR、来源正确性、Groundedness。
3. Workflow：正确分支率、确认前写入数、非法状态转换数。
4. Tool：调用选择正确率、参数正确率、重复写入率、错误重试率。
5. 业务结果：有效解决率、人工接管率、任务完成率、错误业务动作率。

项目演示数据必须标明为合成数据；离线测试通过不能推导为真实酒店业务 KPI。

## 11. 技术选型与演进

| 领域 | 当前建议 | 何时升级 |
|---|---|---|
| Web UI | 继续 Streamlit | 需要多角色真实用户体验时再换前端 |
| 服务端 | 继续 Python 模块化单体 | 有真实部署/团队边界后再拆服务 |
| DB | SQLite | 多并发/多租户/部署要求明确后评估 PostgreSQL |
| LLM | 保留当前模型适配封装 | 需要工具调用/结构化输出时扩展 Provider Adapter |
| RAG | 保留现有检索，补元数据/版本/重排评测 | 语料和检索规模扩大时再评估专用向量库 |
| Workflow | 先用 Python 状态机/Use Case | 长流程持久化与复杂中断恢复成为痛点时评估 LangGraph |
| Skills | 先用版本化 Markdown/YAML + Schema | 多 Agent/多客户端共享时再评估标准化分发 |
| Tools | 先用 Python Tool Registry | 外部 Agent 或独立系统集成时再评估 MCP Server |
| Trace | 结构化日志与 trace_id | 跨服务后接 OpenTelemetry |
| Async Events | SQLite Outbox | 吞吐/可靠性需求证明后再引入消息队列 |

框架不是架构本身。EES 的首要目标是明确领域边界、执行约束和验收行为，再决定是否需要 LangGraph、MCP 或其他运行框架。

## 12. 分阶段实施计划

### Phase 0 — 架构与代码基线对齐
- 固化本设计。
- 明确 Ticket / Task / Feedback 状态语义。
- 确定应用服务与数据库事务边界。
- 保持当前 Draft PR 不合并，直到其代码审查与测试门槛满足。

### Phase 1 — 端到端服务闭环（P0）
- 新增 SubmitServiceRequest Use Case。
- 将对话确认后的建 Ticket 逻辑从 Orchestrator 逐步迁移/委托给 Application Service。
- 创建 Ticket 后按规则创建一个或多个 Task。
- 实现住客本人状态查询与 Feedback。
- 实现 Task 员工处理入口。
- 完成 Ticket/Task/Feedback 的事务、幂等、状态机和失败测试。

### Phase 2 — Skill / Tool / Harness（P1）
- 建立 Tool Registry、Schema、权限元数据。
- 编写三个 Skill。
- 加入执行预算、超时、暂停、恢复、人工接管。
- 保持现有确定性路由作为 fallback，不因引入 LLM Agent 而移除安全规则。

### Phase 3 — RBAC / Audit / Reliability（P1）
- 建立可信 Principal 与角色/部门范围。
- 将权限校验下沉到 Use Case/Service。
- 增加统一业务事件与 Outbox。
- 增加审计 Trace 和故障恢复。

### Phase 4 — 外部集成与运营分析（P2）
- Mock PMS / Notification Adapter 契约。
- 在有可用测试环境与授权后再接真实系统。
- 建立 SLA、任务负载、重复问题和满意度分析。

## 13. P0 发布验收门槛

- 未确认的服务请求正式 Ticket 创建数为 0。
- 同一确认 operation 重放不产生重复 Ticket / Task。
- 订单归属不匹配时不能读取或提交。
- 同一 Ticket 多 Task 的状态与事件一致。
- 任一必要 Task 未完成时 Ticket 不得被误标为已解决。
- 员工跨部门或跨员工越权操作成功数为 0。
- Tool 超时后可查询幂等结果，不盲目重复写入。
- Ticket/Task/Feedback 端到端测试覆盖成功、拒绝、超时、重复、回滚、人工升级。
- 原有 RAG、路由、订单查询和 Ticket 回归无已知退化。
- README、界面和简历表述明确标注合成数据、演示身份与未连接的外部系统。

---

## 14. 关键待决策事项

以下是业务决策，不应由 LLM 或开发人员擅自猜测：

1. 一个 Ticket 拆多个 Task 的具体规则：哪些 issue_type 可拆分，哪些应先由前台分诊？
2. Task 全部完成后，Ticket 是否一律进入 RESOLVED，还是某些类型需要员工复核？
3. 住客不反馈时，是否允许超时自动关闭？若允许，期限与通知策略是什么？
4. Ticket 取消时，已接单或处理中 Task 的处理责任由谁审批？
5. 不同门店是否有不同的服务优先级、SLA 和安全升级规则？

在这些规则确认前，系统应采用保守策略：不自动关闭、不擅自取消已开始执行的任务、不自动承诺赔偿或退款。

## 15. 当前实施结论

EES 现有基础足以支持向模块化单体 Agent 系统演进。下一项最有价值的工程工作不是先引入多 Agent 或 MCP，而是建立 **SubmitServiceRequest 应用用例与统一事务边界**，将当前“对话确认后创建 Ticket”的流程扩展为“确认后创建 Ticket + Task + Event”，再完成员工 Task 处理与住客 Feedback 闭环。

这条路径既延续现有代码，也能形成可展示、可测试、可解释的企业 Agent 设计证据。
