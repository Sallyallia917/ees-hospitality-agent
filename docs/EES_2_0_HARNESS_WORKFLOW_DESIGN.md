# EES 2.0 Harness 与 Workflow 设计

**版本：** 1.0 Draft  
**目标：** 在现有 Python 模块化单体中建立可控、可恢复、可测试的 Agent 执行环境。  
**原则：** 先实现轻量自有 Runtime；只有当长流程状态持久化、复杂中断恢复或并发编排成为明确痛点时，再引入 LangGraph 等框架。

## 1. Harness 的职责边界

Harness 是 Agent 的运行控制层，不是业务规则的替代品。

负责：
- 运行请求生命周期和 Trace。
- 读取/写入会话与 Workflow 状态。
- 选择当前允许的 Skill 和 Tools。
- 调用模型并校验结构化输出。
- 执行工具白名单、参数 Schema、权限和风险门禁。
- 限制模型轮次、工具调用数、耗时和重试。
- 在等待用户确认或人工审批时持久化并暂停。
- 恢复流程时重新读取业务事实。
- 记录模型、Skill、工具、Workflow 和业务结果。

不负责：
- 自行认定订单、Ticket、Task 状态。
- 自行授予用户权限。
- 直接访问 Repository 或 SQL。
- 通过模型自由文本推断写操作成功。
- 绕过 Ticket/Task Service 的状态机与幂等约束。

## 2. 组件结构

```text
services/
  agent_runtime/
    runtime.py              # 单次请求执行入口
    execution_context.py    # Principal / trace / operation / budget
    tool_registry.py        # 工具注册与白名单
    tool_executor.py        # schema / auth / risk / timeout
    model_gateway.py        # 模型适配与结构化输出
    run_store.py            # Workflow checkpoint 接口
    policies.py             # 全局运行策略
    errors.py               # 标准化错误分类
  application/
    submit_service_request.py
    get_guest_service_status.py
    accept_task.py
    complete_task.py
    submit_guest_feedback.py
  workflows/
    service_request_workflow.py
    task_fulfillment_workflow.py
  skills/
    loader.py
    schemas.py
  tools/
    booking_tools.py
    knowledge_tools.py
    service_tools.py
    staff_tools.py
  domain/
    ticket_service.py
    task_service.py
    feedback_service.py
```

这是目标模块划分，不要求一次性创建所有文件。第一阶段可以在现有 `services/` 下增量实现，避免大规模搬迁。

## 3. 一次 Agent Run 的执行序列

1. UI 接收用户消息。
2. 应用层验证 Principal 与请求速率/会话状态。
3. Runtime 创建 trace_id，加载 conversation/workflow checkpoint。
4. 确定当前可用 Skill、Workflow 节点和 Tool allowlist。
5. Model Gateway 请求结构化输出：intent、entities、clarification、proposed_next_step。
6. 校验 Schema；无效输出最多进行有限修复或回退。
7. Workflow 根据确定性规则决定：回答、澄清、读取、等待确认、写操作、人工升级。
8. 若调用 Tool，Tool Executor 再做参数校验、Principal 注入、权限、风险和预算校验。
9. Domain Service 执行业务操作并返回结构化结果。
10. Runtime 将 Tool 结果写入 Trace/Workflow State。
11. 模型可在预算内组织最终答复，但不能改写工具结果的事实含义。
12. 保存 checkpoint；向 UI 返回 answer、状态、是否等待用户/人工和公开资源 ID。

## 4. Workflow 状态模型

建议服务请求流程状态：

- RECEIVED
- UNDERSTANDING
- NEEDS_CLARIFICATION
- VERIFYING
- RETRIEVING_POLICY
- READY_FOR_CONFIRMATION
- AWAITING_GUEST_CONFIRMATION
- SUBMITTING
- SUBMITTED
- IN_PROGRESS
- AWAITING_GUEST_FEEDBACK
- RESOLVED
- ESCALATED
- FAILED
- CANCELLED

状态迁移必须由 Workflow/Use Case 决定；LLM 只能提出候选意图和字段。

关键约束：
- `AWAITING_GUEST_CONFIRMATION → SUBMITTING` 必须验证当前 operation_id、确认 token、Principal 和请求摘要。
- `SUBMITTING → SUBMITTED` 仅在应用用例确认持久化成功后发生。
- 工具超时不能直接进入 FAILED 并重新创建；应先用幂等键查询是否已提交。
- `IN_PROGRESS → AWAITING_GUEST_FEEDBACK` 需要必要 Task 完成并满足业务规则。
- `AWAITING_GUEST_FEEDBACK → RESOLVED` 需要住客确认或明确的经批准自动关闭政策。
- 安全风险可从任意普通状态转入 ESCALATED / SAFETY_HANDOFF。
- 终态不允许由模型直接重开；重开必须经过专门 Use Case。

## 5. 状态机与领域状态的关系

Workflow State 和 Domain State 不应合并：

| Workflow 状态 | 领域事实 |
|---|---|
| AWAITING_GUEST_CONFIRMATION | 尚无正式 Ticket，只有待确认 operation |
| SUBMITTING | 正在执行应用用例，结果可能未知 |
| SUBMITTED | Ticket 已持久化；可能存在 1..N Tasks |
| IN_PROGRESS | 一个或多个 Task 处于执行中 |
| AWAITING_GUEST_FEEDBACK | 所需 Task 已完成，Ticket 等待住客反馈 |
| RESOLVED | Ticket 已按业务规则确认解决 |
| ESCALATED | 需要人工接管；可关联已有 Ticket 或尚未建单的安全事件 |

恢复时必须从 Ticket/Task Service 读取当前领域事实，不能仅依赖旧 checkpoint。

## 6. 执行预算与错误策略

建议初始演示预算（后续由评测数据调整）：

| 控制项 | 初始值 | 超限行为 |
|---|---:|---|
| 模型调用轮次 | 每次 Run 最多 3 | 停止模型循环，转澄清/人工 |
| Tool 调用数 | 每个 operation 最多 8 | 停止自动执行并记录原因 |
| 单次 Tool 超时 | 5–10 秒（按工具类型配置） | 进入错误分类 |
| 自动重试 | 最多 1 次 | 超限后转人工或告知稍后重试 |
| 写操作重试 | 禁止盲目重放 | 先按 idempotency_key 查询原结果 |
| 总执行时长 | 由 UI/部署环境配置 | 保存 checkpoint 后中断 |

错误类别：

- `validation_error`：Schema 或字段错误；不重试，澄清或回退。
- `authorization_error`：权限失败；不重试，拒绝或人工升级。
- `business_conflict`：状态/重复请求冲突；读取当前状态后澄清。
- `not_found`：资源不存在或不可见；不泄露跨用户资源存在性。
- `transient_error`：临时网络/服务错误；仅对安全操作有限重试。
- `timeout_unknown_outcome`：调用超时但结果未知；查询幂等结果，不直接再次写入。
- `internal_error`：记录 trace_id，向用户返回通用错误，不暴露内部堆栈。

## 7. 幂等与恢复策略

每个可写 operation 应有稳定的 operation_id；每个 Tool 写调用应有独立 idempotency_key。

建议规则：
- 用户重复发送同一确认：同一 operation_id 复用原结果。
- HTTP/模型调用超时：先查询 idempotency_key 对应资源。
- 相同 operation_id 但请求摘要变化：返回冲突，不覆盖旧请求。
- 同一 Ticket 的多个 Task 使用可复现的 task key，例如 operation_id + task_type + department。
- 任务创建批次失败：同一数据库事务整体回滚。
- 外部通知失败：Outbox 保留待发送状态，不能回滚已成功的本地 Ticket/Task。
- checkpoint 与业务事务不能假装跨存储原子；要通过 operation 状态、幂等查询和恢复步骤实现一致性。

## 8. 人工接管机制

人工接管不能只返回“请联系工作人员”。交接包应包含：
- trace_id / operation_id
- 当前 Principal 的内部引用（脱敏）
- 订单核验结果，不包含不必要的 PII
- 用户原始诉求与已确认摘要
- intent / entities / 缺失字段
- 已检索知识来源及版本
- 已调用 Tools、结果与错误
- Ticket / Task ID 与当前状态（若已创建）
- 未完成事项、风险级别和升级原因
- 建议人工下一步

人工处理结果应通过受权限保护的 Use Case 写回系统，保留操作者和审计事件。

## 9. 安全门禁

每次工具调用按以下顺序检查：

1. Tool 是否已注册。
2. Tool 是否属于当前 Skill / Workflow allowlist。
3. 输入是否通过 JSON Schema。
4. Principal 是否有效。
5. Principal 是否具备当前 Tool 所需 Permission。
6. 资源是否属于 Principal 可访问范围。
7. 风险策略是否要求用户确认或人工审批。
8. 写操作是否携带有效 operation_id / confirmation / idempotency key。
9. Domain Service 是否允许当前状态转换。
10. 记录调用结果与审计。

不要让 LLM 自己提供 principal_id、role、department 作为可信授权依据。

## 10. Trace 事件结构

每个 Run 至少记录：
- run_started / run_completed
- model_request / model_response（敏感字段脱敏或摘要）
- skill_selected
- workflow_transition
- tool_call_started / tool_call_completed / tool_call_failed
- confirmation_requested / confirmation_received
- human_handoff
- business_resource_created / business_state_changed

事件字段：
- event_id、trace_id、conversation_id、operation_id
- event_type、timestamp
- actor reference、skill_id/version、model_id
- tool_name、latency_ms、outcome
- resource_ids
- error_code
- safe metadata

不要在日志中记录密码、PIN、完整支付信息或不必要的个人信息。原始对话日志应有保留期限与访问控制。

## 11. 自研 Runtime 与框架选择

### 当前建议：轻量自研 Harness

原因：
- 当前流程数量有限且规则清晰。
- 现有 Orchestrator 已有确定性分支逻辑。
- 当前首要风险是领域事务、身份权限和闭环未完成，不是 Agent 图编排能力不足。
- 小型 Runtime 更容易解释、测试和展示架构取舍。

### 评估 LangGraph 的触发条件

当以下需求真实出现时再评估：
- 长流程跨多轮/多小时持久化。
- 人工审批中断与恢复成为核心流程。
- 多分支并发执行与复杂补偿显著增加。
- 需要图级可视化、checkpoint、运行恢复与调试。

即便采用 LangGraph，Ticket/Task Service、权限、幂等与业务规则仍由应用/领域层负责。

### MCP 的适用边界

MCP 是连接模型与外部工具/资源的协议，不是业务流程引擎，也不是权限策略本身。当前工具都在同一 Python 应用内时，普通 Tool Registry 更简单。只有需要让外部 Agent Host、独立服务或多个客户端标准化访问 EES Tools 时，再将稳定接口包装为 MCP Server。

## 12. Harness 验收测试

- 模型输出非法 JSON/Schema 时不调用 Tool。
- 未注册或不在 allowlist 的 Tool 调用被拒绝。
- 模型伪造 actor_id/role 不改变服务端 Principal。
- 未确认的写操作被拒绝。
- 过期/错配 confirmation token 被拒绝。
- Tool 超时后按幂等键查询结果，不重复创建资源。
- 达到最大轮次/工具数后停止执行。
- 人工审批中断后可恢复且重新读取业务状态。
- 用户更换订单或会话后，旧 operation 确认不能提交新请求。
- Prompt Injection 不能扩展工具权限或读取他人订单。
- Trace 可关联一次 Run 中的模型、Skill、Tool、Workflow 与业务资源。
- 敏感信息不出现在普通日志和用户可见工具结果中。

## 13. 分阶段实现

**P0：** Runtime 最小骨架、ExecutionContext、Tool Registry、结构化错误、Read Tools、Prepare/Confirm/Submit 门禁。

**P1：** Workflow checkpoint、Skill Loader、工具超时/预算、人工暂停恢复、统一 Trace。

**P2：** Outbox Dispatcher、外部系统适配、OpenTelemetry、必要时 LangGraph/MCP。

优先完成一条可演示的纵向链路：住客报修 → 澄清 → 订单核验 → SOP 检索 → 明确确认 → Ticket + Task 创建 → 员工处理 → 住客反馈。不要先建设一个没有真实业务闭环支撑的通用 Agent 平台。
