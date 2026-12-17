# EES 2.0.3 退款实现映射与代码核对

- 对应 PRD：`docs/ees-2.0.3-refund-workflow-prd.md`
- 核对分支：`feat/ees-2-0-2-permanent-ticket-dedup`
- 本文性质：代码只读核对与实现拆解；不修改业务代码、演示数据或 SQLite 数据库。

## 1. 核对结论

退款 PRD 的总体方向成立，但实现前需要修正一个关键表述：当前系统**已经在退款申请工单 metadata 中保存申请时读取到的订单与取消政策快照**，但订单记录本身并没有持久化“下单时政策快照”。因此当前快照是“申请时重新读取并保存的政策”，不能证明它就是“订单创建时适用的政策”。

## 2. 当前数据结构与来源

### 2.1 Booking 数据

文件：`data/demo_bookings.json`

现有订单字段包括：
- `booking_id`、`customer_id`、`property_id`、`booking_status`
- `room_type`、`check_in`、`check_out`、`guest_count`
- 早餐/停车权益、`source_channel`、`created_at`
- `cancellation_policy_id`

目前未见以下退款计算必需字段：
- `paid_amount` / 实付金额
- `currency`
- `already_refunded_amount` 或退款流水
- 订单创建时固化的 `cancellation_policy_snapshot`
- 可用于判断渠道退款规则的明确渠道协议/规则版本

结论：当前数据可用于“按政策时间窗判定取消资格”的演示，但不足以计算真实退款金额，也不足以核验历史退款。

### 2.2 Cancellation Policy 数据

文件：`data/demo_cancellation_policies.json`

当前存在两套合成政策：
- `POLICY-REFUND-001-V1`：提前超过168小时免费；超过72且不超过168小时收取订单金额30%；不超过72小时不可取消。
- `POLICY-REFUND-002-V1`：提前超过72小时免费；不超过72小时不可取消。

政策字段包括 `policy_id`、`version`、`timezone`、`effective_from`、`effective_to`、`windows`。窗口使用 `min_hours_before_checkin_exclusive` / `max_hours_before_checkin_inclusive`，可用于明确边界测试。

注意：这些只是项目合成演示政策，不代表任何真实平台或酒店规则。

### 2.3 BookingService / Repository

- `BookingRepository.get_policy(policy_id)` 每次从 `demo_cancellation_policies.json` 读取政策。
- `BookingService.get_my_booking()` 依据订单的 `cancellation_policy_id` 获取政策，并返回政策版本、时区、有效期和窗口。
- BookingService 当前是只读查询服务；没有退款资格计算、金额计算或退款流水查询能力。
- BookingService 返回的 booking allowlist 不包含 `created_at`、支付金额、历史退款额或订单政策快照。

结论：2.0.3 不应把当前 BookingService 的返回结果直接当作完整 RefundCase 输入。应扩展明确的退款只读数据契约；数据不足时进入人工核验。

## 3. 当前退款申请入口

文件：`services/conversation_orchestrator.py`

退款确认分支当前执行：
1. 使用已认证 Principal 重新读取并校验订单归属。
2. 读取当前订单和取消政策。
3. 生成/复用 operation_id。
4. 直接调用 `TicketService.create_ticket()`，category 为 legacy `REFUND_REQUEST`。
5. 将 `booking_snapshot` 与 `cancellation_policy_snapshot` 写入 Ticket metadata。
6. 设置 `execution_boundary=ticket_only_no_refund_execution`，明确当前没有执行退款。

因此 PRD 中“退款入口绕过 ServiceWorkflow”判断正确；但“当前没有政策快照”需要改成“当前只有申请时快照，缺少下单时快照”。

## 4. 当前 Ticket / Task / Workflow 能力

### 4.1 TicketService

- issue type 已规范化为 `CANCELLATION_REFUND`。
- Ticket 状态包括 `SUBMITTED`、`ASSIGNED`、`PROCESSING`、`PENDING_USER`、`ESCALATED`、`RESOLVED`、`CANCELLED`、`CLOSED`。
- 已存在 booking_id + issue_type 永久去重约束；不能用每次 operation_id 直接创建新退款工单来绕过它。

### 4.2 TaskService

- 任务状态已包括 `OPEN`、`ACCEPTED`、`IN_PROGRESS`、`BLOCKED`、`PENDING_REVIEW`、`COMPLETED`、`CANCELLED`。
- 现有 Task 类型尚未包含 `REFUND_VERIFICATION`、`REFUND_POLICY_REVIEW`、`REFUND_EXECUTION` 等专用类型。
- 当前完成校验只要求 `result_summary` 非空；没有根据任务类型验证结构化证据。
- 当前状态转换允许 `IN_PROGRESS -> COMPLETED`，所以“先提交复核、再完成”并非强制路径。若退款任务要求证据复核，必须增加任务类型级完成门禁，而不能只依赖 UI 提示。

### 4.3 ServiceWorkflow

- 当前 `TASK_PLANS` 仅覆盖维修、清洁、发票，是静态的一阶段映射。
- `submit_service_request()` 可创建 Ticket + 单个 Task，并对 Task 使用稳定幂等键。
- `sync_ticket_status()` 已保留“所有 Task 完成后 Ticket 仍停留 PROCESSING，等待人工确认”的规则。
- Refund 是多阶段条件流，不宜只向 `TASK_PLANS` 加一个静态退款条目。建议新增 `RefundService` / `RefundWorkflow`，复用 TicketService、TaskService 的持久化和状态同步能力。

### 4.4 App 装配

文件：`app.py`

应用已创建 TicketService、TaskService、ServiceWorkflow，并将 ServiceWorkflow 注入 ConversationOrchestrator。也就是说，当前不是缺少应用层对象装配，而是退款确认分支没有调用注入的 workflow。

## 5. PRD 需要补充/修订的决策

1. **政策快照等级**：区分 booking-time snapshot（下单时快照）与 request-time snapshot（退款申请时重新读取的快照）。后者不能替代前者。
2. **历史数据兼容**：旧订单只有 policy_id 时，若该 policy_id 对应版本可被证明不可变且适用订单创建时点，才可作为可验证版本；否则进入 `MANUAL_REVIEW`。不得静默采用当前政策。
3. **金额数据不足**：当前订单样本没有支付金额与退款流水。2.0.3 需明确补充合成订单字段，或将退款金额状态标记为 `INSUFFICIENT_DATA`。不能凭政策百分比生成看似真实的退款金额。
4. **任务证据校验**：专用退款任务应采用结构化 payload 校验；单纯填写 result_summary 不足以完成金额核验或人工模拟执行。
5. **复核状态强制性**：退款任务不能允许从 IN_PROGRESS 直接跳到 COMPLETED；需先 PENDING_REVIEW，再由具备复核角色的操作者完成，或明确采用等效的服务层校验。
6. **永久去重与再次申请**：同一订单已有退款 Ticket 时，重试应返回 canonical Ticket / RefundCase。新的申请轮次不在 2.0.3 自动创建；先提供“已有申请处理中/已终态”的安全处理策略。

## 6. 推荐实现拆分

### Phase A：先建立确定性规则与只读数据契约
- 新增 RefundPolicyEvaluator（纯函数，无 LLM 参与）。
- 明确输入：入住时间、申请时间、时区、政策窗口、币种、实付金额、已退款金额、规则来源等级。
- 所有金额以整数最小货币单位存储；当前 demo 如仅人民币，使用分。
- 为合成订单增加明确标注的 demo 支付金额/币种/历史退款字段；旧数据缺失时不猜测。
- 完成时间窗口边界、时区、缺失政策、订单状态和重复退款测试。

### Phase B：退款业务持久化
- 新增 RefundCase 与 append-only RefundEvent。
- RefundCase 通过唯一 ticket_id 关联 Ticket；同一 ticket 只允许一个 RefundCase。
- RefundEvent 记录每次决策、核验、住客确认及人工执行结果。
- 对旧 Ticket metadata 中已有的申请时快照进行兼容读取；不回写或覆盖历史 metadata。

### Phase C：接通统一入口和首个后台任务
- ConversationOrchestrator 退款确认分支调用 RefundWorkflow，而非直接创建孤立 Ticket。
- RefundWorkflow 创建/复用 canonical Ticket，随后创建 RefundCase 和首个条件任务。
- 明确事务失败补偿：Ticket 已创建但 RefundCase/Task 创建失败时，重试可恢复，不生成重复对象。
- 2.0.3 P0 先实现规则核验或退款核验任务；不在第一轮同时引入审批、协商和支付执行全套流程。

### Phase D：任务证据与工单状态
- 增加退款任务类型与结构化证据 schema。
- 退款核验任务必须验证金额字段、规则版本、计算依据和核验人。
- 退款执行（如保留在 2.0.3 demo）必须记录 `MANUAL_DEMO`，并校验实际金额、操作者、时间和凭证引用；不能把人工输入等同于支付渠道回执。
- Ticket 只反映服务请求处理状态；RefundCase 才是退款业务状态权威来源。

## 7. 实施前置清单

### 可由开发直接处理
- 扩展 BookingRepository / BookingService 的退款只读数据契约。
- 新增规则 evaluator、RefundCase/RefundEvent 存储、RefundWorkflow。
- 调整任务类型和证据校验。
- 增加自动化测试和演示用例。
- 保留现有数据库文件和迁移前备份，不做数据清理。

### 需要产品/用户确认
- demo 订单支付金额：是否接受我为现有合成订单补充虚构的实付金额、币种和历史退款字段，并在 UI/文档显著标注“合成演示数据”？
- 2.0.3 的执行范围：建议先交付“退款资格判断 + 金额试算 + 退款核验 Task + 人工确认闭环”；真实支付与人工执行凭证放到后续版本。是否接受？
- 规则快照迁移：对历史订单缺少下单时快照的情况，建议全部标记为“需人工核验”，不反推、不补造历史快照。是否接受？

---

**代码核对结论**：当前项目有可复用的订单政策查询、退款申请工单快照、Ticket/Task 持久化和通用任务状态联动；但缺少可证明的下单时政策快照、退款金额数据、退款规则 evaluator、RefundCase/RefundEvent、退款专用任务证据校验，以及退款工作流入口接通。应先补齐这些边界，再开始业务代码实现。

---

## 8. Implementation update — 2026-12-13

The initial 2.0.3 implementation has now been integrated on
`feat/ees-2-0-3-refund-workflow`.

### Implemented

- `RefundPolicyEvaluator`: deterministic eligibility calculation based on the immutable order-time policy snapshot. Missing snapshots, invalid policy windows, invalid timezones, unsupported order states, and invalid refund history fail closed to `MANUAL_REVIEW`.
- `RefundCaseService`: SQLite persistence for RefundCase and append-only RefundEvent, including guarded case-status transitions.
- `RefundWorkflow`: creates the refund Ticket, RefundCase, and first conditional Task. It rejects reusing an unrelated existing Ticket for a refund case.
- Conversation and app wiring: the Streamlit app injects the refund workflow and all services share the same configured SQLite database.
- Data boundary: ordinary guest booking details no longer return payment amount, historical refund amount, order-time policy snapshot, or synthetic-payment marker. A separate owner-authorized lookup supplies these fields to the refund workflow.
- Task evidence: `REFUND_POLICY_REVIEW` and `REFUND_VERIFICATION` tasks cannot be completed without their required structured evidence. Refund amount evidence is checked against the paid and already-refunded balance.
- Status projection: completion of a refund verification task moves RefundCase to `VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION`; the Ticket remains non-terminal until staff confirms the service outcome.

### Validation

- Focused TaskService suite: 27 passed.
- Full pytest suite: 210 passed.
- MVP 1.2 workflow: passed, including unit tests, RAG evaluation, MVP 1.1 routing regression, and MVP 1.2 hybrid routing evaluation.

### Remaining scope boundaries

- Payment and booking data are synthetic demonstration data.
- No payment gateway, PMS, or OTA is connected.
- No automatic payment execution or money movement is performed.
- Manual confirmation remains required after staff verification.
- The branch is available as a draft pull request against the 2.0.2 baseline; it has not been merged.

