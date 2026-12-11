# EES 2.0.3 退款业务闭环 PRD

- 版本：2.0.3（产品设计基线）
- 状态：待产品验收，本文档阶段不包含业务代码变更
- 适用分支：`feat/ees-2-0-2-permanent-ticket-dedup`
- 核心目标：将“取消/退款申请”从单一服务工单升级为可审计、可核验、有人机边界的退款业务流程。

## 1. 背景与当前实现基线

当前代码已具备：
- `TicketService`：工单创建、状态流转、订单+问题类型永久去重。
- `TaskService`：任务创建、状态流转、幂等键、append-only `task_events`。
- `ServiceWorkflow`：任务创建及任务状态向工单状态的投影。
- `TicketService` 已将旧 `REFUND_REQUEST` 规范化为 `CANCELLATION_REFUND`。
- 工单状态包含 `SUBMITTED / ASSIGNED / PROCESSING / PENDING_USER / ESCALATED / RESOLVED / CANCELLED / CLOSED`。
- 任务状态包含 `OPEN / ACCEPTED / IN_PROGRESS / BLOCKED / PENDING_REVIEW / COMPLETED / CANCELLED`。

当前缺口：
1. 退款确认分支在 `ConversationOrchestrator` 中直接创建 Ticket，没有经过 `ServiceWorkflow`。
2. `TASK_PLANS` 尚无 `CANCELLATION_REFUND`，退款工单不会自动创建后台 Task。
3. 当前取消政策查询结果被保存为工单 metadata 快照，但还没有独立的 RefundCase、规则计算和退款事件审计。
4. 当前版本不连接真实支付系统，不具备真实退款执行能力。

## 2. 产品目标与非目标

### 2.1 目标
- 对订单取消政策进行确定性判断，区分全额、部分、不可退款、需人工核验。
- 对退款金额进行可解释、可复核的计算。
- 将退款申请、核验、住客确认、审批、人工执行、争议处理串成状态明确的流程。
- 保证 Ticket、Task、RefundCase 各自表达不同业务事实。
- 所有关键决策和人工操作可追溯；重试不会重复创建业务对象。
- 对住客展示安全、准确的进度，不将“任务完成”误报为“退款到账”。

### 2.2 非目标
- 2.0.3 不接入真实支付渠道，不调用真实退款 API。
- 不自动修改 PMS 订单状态、取消预订或释放房态。
- 不允许 LLM 自主决定退款资格、扣费金额或执行资金操作。
- 不在本版本建设复杂的多级审批配置平台。

## 3. 核心领域职责

| 模块 | 负责内容 | 不负责内容 |
|---|---|---|
| Booking / Policy | 提供订单、支付、入住时间及适用规则快照 | 不决定人工例外 |
| RefundPolicyEvaluator | 按确定性规则计算资格、金额、依据 | 不理解自由文本并猜测政策 |
| RefundCase | 保存一次退款业务申请及当前退款业务状态 | 不替代 Ticket 或 Task |
| TicketService | 面向住客的服务请求、沟通、升级与解决 | 不代表资金已到账 |
| TaskService | 面向员工的核验、审批、执行、协商任务 | 不独立决定退款业务最终状态 |
| Conversation / LLM | 意图理解、信息收集、解释已确认结果、沟通 | 不计算或臆造退款规则，不调用支付执行 |

## 4. 规则输入与决策

### 4.1 必要输入
- `booking_id`、订单状态。
- 订单创建时适用的取消政策快照及版本。
- 预订时间、计划入住时间、政策截止时间及其时区。
- 实际支付金额、已退款金额。
- 退款申请时间。
- 政策约定的违约金、不可退费用及特殊约定。

规则快照优先级：订单创建时保存的政策快照 > 可验证的订单关联政策版本。若快照缺失，不得直接以当前商家政策替代历史规则；应进入人工核验。

时间规则必须明确时区、截止时间的计算方式和边界是否包含截止时刻。不得仅凭“提前两天”等自然语言由 LLM 推断精确边界。

### 4.2 决策类型
- `FULL_REFUND`：按规则可全额退款。
- `PARTIAL_REFUND`：按规则扣除约定费用后部分退款。
- `NO_REFUND`：按规则不可退款。
- `MANUAL_REVIEW`：政策缺失、冲突、特殊承诺或例外。
- `INSUFFICIENT_DATA`：订单或金额数据不足，无法计算。

建议计算式（所有金额均为整数分）：

`refundable_amount = max(0, paid_amount - penalty_amount - non_refundable_fee - already_refunded_amount)`

每个扣费项必须能追溯到政策条款或经授权的人工结论。金额不得使用浮点数存储。计算前先校验订单状态、支付金额、历史退款和政策版本；出现负数、超额退款或字段冲突时转人工核验。

### 4.3 决策顺序
1. 验证住客身份及订单归属。
2. 校验订单状态是否允许申请。
3. 读取订单级政策快照及版本。
4. 校验支付金额、历史退款及时间字段。
5. 根据确定性规则计算资格和金额。
6. 检查例外、冲突及数据完整性。
7. 输出决策类型、计算结果、政策依据和待人工确认项。

## 5. RefundCase 数据模型

建议新增 `refund_cases` 表，一张 Ticket 对应一个 RefundCase，一个 RefundCase 可关联多个 Task。

| 字段 | 类型/说明 |
|---|---|
| `refund_case_id` | 主键 |
| `ticket_id` | 唯一关联工单 |
| `booking_id` | 订单标识 |
| `guest_id` | 住客标识 |
| `refund_status` | 退款业务状态 |
| `decision_type` | 上述决策类型 |
| `decision_reason` | 可解释的判断依据 |
| `policy_snapshot_json` | 适用政策快照 |
| `policy_version` | 政策版本 |
| `paid_amount` | 实付金额，整数分 |
| `penalty_amount` | 违约金，整数分 |
| `non_refundable_fee` | 不可退费用，整数分 |
| `already_refunded_amount` | 已退款金额，整数分 |
| `refundable_amount` | 本次建议退款金额，整数分 |
| `guest_confirmation` | PENDING / ACCEPTED / REJECTED |
| `created_at / updated_at` | UTC 时间 |

约束：
- `ticket_id` 唯一，避免一个工单出现多个退款业务主记录。
- 退款业务状态变更通过 RefundEvent 记录。
- 同一订单+问题类型的永久工单去重规则保持不变。重复申请命中既有 Ticket 时，不能静默覆盖原 RefundCase；应返回既有申请状态，并引导追加说明或人工复核。若确需新一轮退款业务，必须先定义独立的业务幂等键/申请轮次规则，不能擅自绕过现有永久去重约束。

## 6. RefundCase 状态机

建议状态：
- `REQUESTED`：已确认提交申请。
- `POLICY_CHECKING`：政策核验中。
- `PENDING_VERIFICATION`：等待订单及金额核验。
- `PENDING_GUEST_CONFIRMATION`：退款方案已生成，等待住客确认。
- `PENDING_APPROVAL`：需要授权审批。
- `PENDING_EXECUTION`：方案已确认并获批，等待人工执行。
- `REFUNDING`：人工执行处理中，尚未核验完成。
- `REFUNDED`：全额退款结果已核验。
- `PARTIALLY_REFUNDED`：部分退款结果已核验。
- `REJECTED`：依据规则或授权审批拒绝。
- `DISPUTED`：住客对方案或结果提出异议。
- `CANCELLED`：申请经允许撤销，且不存在未处理的资金执行风险。

状态边界：
- `NO_REFUND` 不是 `REFUNDED`；规则不可退应进入待住客确认/拒绝结论流程，不能伪装成退款成功。
- 规则信息不足进入 `POLICY_CHECKING` 并创建核验任务。
- 退款执行任务完成不自动等于 `REFUNDED`；必须校验执行凭证和实际金额。
- 退款失败需保留失败结果与证据，进入人工处理；不得回写为成功。
- 住客异议进入 `DISPUTED`，解决后根据协商结果回到待确认/审批/执行，或转拒绝结论。

## 7. Task 类型与创建条件

| Task type | 部门 | 创建时机 | 完成所需证据 |
|---|---|---|---|
| `REFUND_POLICY_REVIEW` | FRONT_DESK | 规则缺失、冲突或例外 | 政策版本、条款依据、核验结论、核验人 |
| `REFUND_VERIFICATION` | FINANCE | 退款申请进入核验 | 订单、实付、已退款、扣费项、建议退款金额及核验人 |
| `REFUND_APPROVAL` | MANAGEMENT | 超出常规规则或命中审批条件 | 审批人、时间、批准/拒绝、理由 |
| `REFUND_EXECUTION` | FINANCE | 住客接受方案且必要审批通过 | 实际金额、执行时间、凭证/流水引用、执行人；标明人工模拟 |
| `REFUND_NEGOTIATION` | FRONT_DESK | 住客提出异议后 | 异议内容、协商方案、住客确认、后续安排 |

任务生成采用条件化、按阶段创建，不在申请时一次性创建所有任务：
- 规则明确：创建 `REFUND_VERIFICATION`。
- 规则缺失/冲突：先创建 `REFUND_POLICY_REVIEW`，核验后再创建金额核验。
- 住客接受方案：必要时创建审批；通过后创建执行。
- 住客提出异议：创建协商任务。
- 不可退款且住客接受解释：不创建退款执行任务。
- 不允许以单一通用 `BILLING_REVIEW` 代替上述语义明确的退款任务。

## 8. 三套状态的协作规则

### 8.1 状态职责
- RefundCase：退款资格、住客确认、审批、退款结果。
- Task：员工当前执行步骤及其证据。
- Ticket：住客服务请求的受理、沟通、升级和解决进度。

### 8.2 推荐投影关系

| RefundCase 状态 | Ticket 状态建议 | 说明 |
|---|---|---|
| REQUESTED | SUBMITTED | 已提交 |
| POLICY_CHECKING / PENDING_VERIFICATION | PROCESSING | 后台核验 |
| PENDING_GUEST_CONFIRMATION | PENDING_USER | 等待住客决定 |
| PENDING_APPROVAL / PENDING_EXECUTION / REFUNDING | PROCESSING | 审批或人工执行 |
| DISPUTED | ESCALATED | 需要人工协调 |
| REFUNDED / PARTIALLY_REFUNDED / REJECTED | PROCESSING 或 PENDING_USER | 仍需结果沟通和人工确认 |
| CANCELLED | 按现有取消规则 | 需校验任务及资金执行风险 |

该表是业务投影建议，不应直接把 RefundCase 状态值复制成 Ticket 状态。Ticket 的最终 `RESOLVED` 仍须满足：关联任务全部完成或经合规取消、退款结果已核验（如适用）、住客沟通完成、员工人工确认。随后才可按现有规则归档为 `CLOSED`。

### 8.3 现有 ServiceWorkflow 的复用要求
- 退款申请入口统一经过业务工作流，不再由 ConversationOrchestrator 绕过工作流直接创建孤立 Ticket。
- 现有 `TASK_PLANS` 只适合单阶段任务；退款需要条件化多阶段任务编排，建议新增 RefundWorkflow/RefundService，不把复杂条件硬塞进静态 `TASK_PLANS`。
- 任务状态变化后继续复用 `sync_ticket_status()`，但退款状态不能只由 Task 状态推导。
- 需避免“任务全部 COMPLETED 就自动退款成功”；退款结果以 RefundCase 核验结果为准。

## 9. 任务完成与复核规则

建议执行人提交结果后先进入 `PENDING_REVIEW`，由复核人检查证据后再 `COMPLETED`。至少要求：
- POLICY_REVIEW：政策版本、条款、结论、核验人。
- VERIFICATION：金额字段齐全、计算可复现、核验人。
- APPROVAL：授权人、审批结论、时间、理由。
- EXECUTION：实际金额、执行人、时间、凭证引用；当前演示须标注 `execution_mode=MANUAL_DEMO`。
- NEGOTIATION：异议记录、协商方案、住客确认或明确未达成一致的结果。

无证据不得完成对应任务。执行凭证不合法、金额不一致或复核失败时，任务不得完成，RefundCase 不得进入成功状态。

## 10. 幂等、去重与审计

- RefundCase 创建键建议由 Ticket ID 唯一约束保证。
- 每一阶段 Task 使用稳定幂等键，例如 `refund:{refund_case_id}:verification:v1`；重试不得产生重复任务。
- RefundEvent 使用 append-only 事件记录关键业务变化，不允许更新或删除历史事件。
- 事件至少记录：事件 ID、RefundCase ID、事件类型、操作者/模块、发生时间、前后状态、关键金额、政策版本、原因、证据引用。
- 事件类型建议：`REFUND_REQUESTED`、`POLICY_EVALUATED`、`POLICY_REVIEWED`、`AMOUNT_CALCULATED`、`VERIFICATION_COMPLETED`、`GUEST_ACCEPTED`、`GUEST_DISPUTED`、`APPROVAL_GRANTED`、`APPROVAL_REJECTED`、`EXECUTION_SUBMITTED`、`EXECUTION_VERIFIED`、`EXECUTION_FAILED`、`REFUND_RECONCILED`。
- 同一订单永久去重命中既有工单时，必须返回 canonical Ticket/RefundCase，不得再次创建；进度查询不能创建任务或改变业务状态。

## 11. 住客沟通边界

- 仅向住客展示其本人订单及退款申请的安全摘要。
- 不展示员工内部备注、审批权限信息、支付凭证敏感字段或原始 metadata。
- 住客确认退款方案与确认“已经退款”必须是不同动作。
- 明确提示：当前演示系统只记录人工执行结果，不会实际向支付渠道发起退款。
- 对不可退款情况说明政策依据；若住客提出异议，转人工协商，不与住客争辩或擅自承诺例外。

## 12. 2.0.3 实施范围与验收

### P0 必须完成
1. 退款规则输入结构、规则快照读取及缺失/冲突处理。
2. 确定性资格判断与金额计算（整数分）。
3. RefundCase 持久化及 RefundEvent append-only 审计。
4. 退款确认入口接入统一工作流，确保 Ticket 与 RefundCase 创建具备幂等性。
5. 退款核验 Task 创建及完成证据校验。
6. 退款业务状态与 Ticket 状态协作；不误报退款成功。
7. 住客安全进度展示与清晰的人工模拟执行边界。

### P1 可纳入 2.0.4
- 完整审批任务及权限模型。
- 争议协商的完整闭环和重新报价/再确认机制。
- 复杂任务依赖、超时升级及异常补偿。
- 多轮退款申请/部分退款轮次策略（先解决与永久工单去重规则的兼容定义）。

### P2 2.1
- PMS/订单系统实时规则快照。
- 支付渠道退款 API、回调、对账及真实交易状态核验。
- 生产级身份、权限、审计与密钥管理。

### 验收用例
1. 免费取消期限内：计算全额退款，金额与规则一致。
2. 部分退款：按明确条款扣除违约金，计算正确。
3. 超过不可退款时限：返回不可退款依据，不创建执行任务。
4. 政策缺失或冲突：转人工政策核验，不由 LLM 猜测。
5. 订单/金额字段不足：阻断金额计算或转人工，不默认全额退款。
6. 住客未接受方案：不得创建退款执行任务。
7. 住客提出异议：创建协商任务，Ticket 进入人工升级处理。
8. 重复确认、请求重试、进度查询：不重复创建 Ticket、RefundCase 或 Task。
9. 执行任务无有效凭证：不能完成，RefundCase 不得进入 REFUNDED。
10. 执行金额与核验金额不一致：标记异常，不能误报成功。
11. 任务全部完成但员工未确认结果：Ticket 不得 RESOLVED。
12. 不可退款结论经住客接受并完成人工确认后，才允许工单解决。
13. 终态工单再次被命中：不自动重开、不创建新 Task。
14. 退款事件可按时间顺序完整追溯，历史事件不可更新或删除。

## 13. 关键风险与待产品验收项

1. **永久去重与多轮退款**：当前规则是一订单+问题类型永久唯一。2.0.3 先复用既有 canonical Ticket/RefundCase；多轮退款申请不能擅自创建第二张工单，需在后续版本定义轮次模型。
2. **政策快照质量**：当前数据源是否完整提供订单级政策快照，需通过 BookingService 数据结构核验；缺失即走人工核验。
3. **执行凭证**：演示环境仅支持人工模拟凭证，不等于支付渠道回执。
4. **权限与复核分离**：当前 staff 身份为演示实现；不能宣称生产级权限隔离。
5. **状态投影**：Ticket 现有状态机不应被退款状态直接覆盖；RefundCase 是退款业务事实的唯一权威来源。

---
本文档定义 2.0.3 的产品行为与验收边界。实现前需先完成字段与现有 BookingService 数据映射核对，并按本文件的 P0 范围拆分开发任务。
