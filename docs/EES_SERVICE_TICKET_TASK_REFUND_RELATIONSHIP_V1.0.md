# EES 服务工单、任务单与退款单关系模型 V1.0

- 状态：目标领域模型（用于 2.0.4 架构设计）
- 原则：保留现有 Ticket 永久去重能力，同时支持同一订单多次独立退款申请和完整服务历史。

## 1. 核心关系

推荐关系：

```text
Booking 1 ───── N Ticket（按 issue_type 形成长期服务线程）
Ticket 1 ────── N RefundCase（每次退款申请独立一条）
Ticket 1 ────── N Task（服务工单下的人工工作）
RefundCase 1 ── N Quote（报价版本）
RefundCase 1 ── N Appeal（多次申诉）
RefundCase 1 ── N RefundExecution（每次渠道执行尝试）
RefundCase 1 ── N Task（退款专属任务）
Booking 1 ───── N ServiceEvent
Ticket 1 ────── N ServiceEvent
RefundCase 1 ── N ServiceEvent
Task 1 ──────── N ServiceEvent
NotificationOutbox N ── 1 ServiceEvent
```

Ticket 是订单问题的长期服务线程；RefundCase 是一次独立退款业务。二者不能继续采用一对一限制。

## 2. 为什么不取消 Ticket 永久去重

现有 2.0.2 的永久去重用于防止同一订单、同一问题类型重复建立多个服务工单。这一能力应保留，因为用户多次追问、补充材料或重新申请退款时，人工需要看到连续服务历史。

但退款申请本身具有独立生命周期。一次申请可能被拒绝、撤销、过期或执行失败；之后用户仍可再次申请。因此：

- 同一 Booking + issue_type 可以定位到同一个 canonical Ticket。
- 每次新的退款申请创建新的 RefundCase。
- 不得把新申请写回旧 RefundCase。
- 新 RefundCase 关联既有 Ticket，并关联之前的 RefundCase 历史。
- 对同一未结束申请的重复提交，按 operation_id/idempotency_key 幂等返回原 RefundCase。

## 3. 建议数据表

### bookings（现有订单数据/只读快照）
关键字段：
- booking_id（PK）
- guest_id
- booking_status
- check_in / check_out
- paid_amount_minor
- refunded_amount_minor（可由执行事实汇总，但需对账）
- currency
- policy_snapshot_id

### tickets（现有表，保留）
关键字段：
- ticket_id（PK）
- booking_id
- guest_id
- issue_type
- status
- description
- metadata
- idempotency_key
- created_at / updated_at
- duplicate_of_ticket_id

唯一性：保留 canonical booking_id + issue_type 的永久唯一策略。Ticket 是服务线程，不是单次退款申请。

### refund_cases（调整现有表）
建议字段：
- refund_case_id（PK）
- ticket_id（FK，取消当前 UNIQUE 限制）
- booking_id（FK/业务关联）
- guest_id
- application_no / sequence_no
- parent_refund_case_id（可空，指向前次申请）
- refund_status
- decision_json（逐步迁移为结构化字段）
- booking_snapshot_json
- policy_snapshot_json
- idempotency_key（申请级唯一）
- created_at / updated_at

约束：
- ticket_id 不再唯一。
- 同一个 operation_id/idempotency_key 重放不得重复创建。
- 历史 RefundCase 不可删除或复用。
- 新申请必须读取同一 Ticket 下的服务历史和累计退款事实。

### refund_quotes（新增）
- quote_id（PK）
- refund_case_id（FK）
- version
- status
- decision
- paid_amount_minor
- penalty_amount_minor
- refundable_amount_minor
- currency
- policy_snapshot_id / policy_version
- calculation_detail_json
- rule_version
- presented_at
- expires_at
- accepted_at / declined_at
- created_by / created_at

唯一性：refund_case_id + version 唯一。报价只追加，不覆盖。

### refund_appeals（新增）
- appeal_id（PK）
- refund_case_id（FK）
- previous_appeal_id（可空）
- appeal_sequence
- status
- guest_statement_original
- normalized_reason
- evidence_refs_json
- reviewer_id / reviewer_role
- review_result / review_reason
- decided_at / created_at

唯一性：refund_case_id + appeal_sequence 唯一。每次申诉独立记录。

### refund_executions（新增）
- execution_id（PK）
- refund_case_id（FK）
- quote_id（FK）
- attempt_no
- execution_status
- payment_channel
- channel_request_id
- channel_transaction_id
- amount_minor
- currency
- idempotency_key
- submitted_at
- channel_response_json
- completed_at
- failure_code / failure_reason
- created_at

唯一性：refund_case_id + attempt_no 唯一；idempotency_key 唯一。每次重试新增记录，禁止覆盖失败尝试。

### tasks（调整现有表）
保留 ticket_id，新增：
- refund_case_id（nullable FK）
- task_type
- department
- assignee_id
- status
- result_evidence_json
- idempotency_key
- created_at / updated_at

这样普通服务 Task 仍可只关联 Ticket；退款 Task 同时关联 Ticket 与 RefundCase。不要只靠 task.description 或 Ticket metadata 猜测其属于哪次退款。

建议新增任务类型：
- REFUND_POLICY_REVIEW
- REFUND_MANUAL_REVIEW
- REFUND_EVIDENCE_COLLECTION
- REFUND_VERIFICATION
- REFUND_EXECUTION
- REFUND_APPEAL_REVIEW
- REFUND_NEGOTIATION
- REFUND_CHANNEL_RECONCILIATION

### service_events（新增统一服务事件表）
- event_id（PK）
- sequence_no（按聚合对象或全局分配）
- booking_id
- ticket_id（nullable）
- refund_case_id（nullable）
- quote_id（nullable）
- appeal_id（nullable）
- task_id（nullable）
- execution_id（nullable）
- event_type
- actor_type / actor_id / actor_role
- source_channel
- original_content（用户原始表达/必要时引用对话记录）
- payload_json（结构化信息）
- occurred_at / recorded_at
- correlation_id / causation_id

采用 append-only；更新/删除由数据库触发器禁止。保留现有 task_events 和 refund_events，逐步以 service_events 做统一查询投影，避免一次性破坏已有审计逻辑。

### notification_outbox（新增）
- notification_id（PK）
- event_id（FK）
- recipient_group / recipient_id
- priority
- payload_json
- delivery_status（PENDING/SENT/FAILED/RETRY）
- retry_count
- next_retry_at
- delivered_at
- last_error
- idempotency_key

业务事件与 Outbox 记录应在同一数据库事务写入。后台投递器负责实时投递/轮询、失败重试和去重。当前 Streamlit Demo 可先实现工作台待办列表与定时刷新模拟，不宣称真实推送集成。

## 4. Ticket、RefundCase、Task 状态职责

- Ticket：服务线程状态，反映整体服务处理情况。
- RefundCase：一次退款申请的业务状态。
- Task：人工具体工作项状态。
- Quote：报价版本和用户决策状态。
- Appeal：申诉处理状态。
- RefundExecution：渠道执行状态。

状态不能互相替代。例如：
- Task COMPLETED 不代表 RefundCase REFUND_RECORDED。
- RefundCase REJECTED 不代表 Ticket 不再接收后续申诉/协商。
- Quote ACCEPTED 不代表支付渠道已提交。
- RefundExecution SUBMITTED 不代表退款成功。
- 渠道 SUCCEEDED 且有真实凭证后，RefundCase 才能 REFUND_RECORDED。

Ticket RESOLVED 的条件应综合所有关联 RefundCase、必要 Task、用户通知及其他服务事项；不能只看单个 Task。

## 5. 服务时间线查询

以 Booking 为入口，按时间聚合：
- Booking 订单事实和历史政策；
- canonical Ticket 及其历史；
- 所有 RefundCase；
- 每个 RefundCase 的 Quote、Appeal、Task、RefundExecution；
- 用户原始反馈、AI 结构化判断、人工审批和通知投递记录。

查询结果应支持两种视图：
1. 客服快速摘要：当前状态、上次处理、用户最新诉求、缺失证据、待处理动作、责任部门。
2. 完整审计时间线：所有事件按 occurred_at/sequence 排序，保留 actor、来源、关联对象和原始证据引用。

## 6. 迁移原则

1. 不删除、不覆盖现有 Ticket、Task、TaskEvent、RefundCase、RefundEvent。
2. 先备份 SQLite 数据库，再新增表和 nullable 字段。
3. 对现有 refund_cases.ticket_id UNIQUE 约束，采用安全迁移重建表的方式移除；迁移前验证外键、记录数和历史关系。
4. 现有 RefundCase 迁移后默认视为该 Ticket 的第一笔申请，生成 application_no=1。
5. 现有 Task 通过 ticket_id 与现有 RefundCase 关联；若同一 Ticket 下已有多个 RefundCase，必须通过明确关联证据迁移，不能猜测。
6. 历史事件可保留原表并在查询层聚合；不要伪造缺失的历史报价、申诉或渠道执行记录。
7. 每一步迁移都要有备份、前置条件检查、事务和可验证报告。
