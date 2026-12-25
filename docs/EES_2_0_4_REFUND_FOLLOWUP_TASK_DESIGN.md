# EES 2.0.4 Task 与 Refund Appeal / Negotiation 集成设计

- 目标分支：`feat/ees-2-0-4-refund-domain`
- 设计范围：申诉与协商产生的后续人工工作项
- 本文为设计决策稿，不代表代码实现或数据库迁移已完成。

## 1. 现状约束

1. Ticket 按 `booking_id + issue_type` 永久 canonical 去重。相同订单问题不会因为历史 Ticket 终结而创建第二张 canonical Ticket。
2. Ticket 的 `RESOLVED`、`CANCELLED`、`CLOSED` 是终态；状态机没有 reopen transition。
3. Task 的 `COMPLETED`、`CANCELLED` 也是终态，不允许恢复。
4. Task 当前必须关联 Ticket；创建时拒绝终态 Ticket。
5. Task 已有 nullable `refund_case_id`，创建时校验 RefundCase 存在且属于同一 Ticket；该字段可用于按申请查询任务。
6. ServiceWorkflow 在 Ticket 终态时停止状态投影，不会因 Task 变化自动重开 Ticket。

## 2. 设计决策

**保留原 canonical Ticket 与其终态；允许指定类型的 RefundCase 后续 Task 关联该终态 Ticket，但不重开 Ticket，也不把后续 Task 状态投影回 Ticket。**

不采用以下方案：

- 不创建第二张相同 booking/issue 的 Ticket：会破坏永久去重语义。
- 不重开已终态 Ticket：会破坏既有终态状态机和历史服务结论。
- 不把 Appeal / Negotiation 仅放进 Task metadata：缺少正式关联与可查询性。
- 不复制一个“后续 Ticket”作为绕行方式：会造成同一订单同类问题多个服务主线程。

后续人工工作以 `Task.refund_case_id` 精确关联具体申请，并保留 `Task.ticket_id` 指向原始服务线程。Ticket 代表原始问题线程；RefundCase 代表一次退款申请；后续 Task 代表该申请终结后新增的复核/协商工作。

## 3. 后续 Task 类型

新增两个专用类型：

| Task 类型 | 触发场景 | 部门 | 业务目标 |
|---|---|---|---|
| `REFUND_APPEAL_REVIEW` | 一笔申诉成功创建 | FRONT_DESK 或 MANAGEMENT（按权限配置） | 核对新证据与新事实，形成独立审核结论 |
| `REFUND_NEGOTIATION_RESPONSE` | 一条新的住客协商意见成功写入 | FRONT_DESK | 阅读上下文并提出下一正式方案或说明处理动作 |

创建限制：

- 只有上述两个 follow-up 类型可以关联终态 Ticket。
- follow-up Task 必须提供 `refund_case_id`；RefundCase 的 `ticket_id` 必须等于 Task.ticket_id。
- 普通维修、清洁、财务核验等 Task 仍不得挂到终态 Ticket。
- 不允许 duplicate Ticket 创建 Task。
- 幂等重放先返回原 Task；幂等键跨 Ticket 或 RefundCase 冲突必须拒绝。

## 4. 幂等与任务粒度

### Appeal

- 每个 Appeal 对应一个 `REFUND_APPEAL_REVIEW` Task。
- 幂等键：`refund-appeal-review:{appeal_id}`。
- 相同 Appeal 的重复消息只返回同一 Task。
- 只有上一笔 Appeal 已审核结束，且用户提交了新证据/事实后，才会创建新的 Appeal 和新的 Task。
- 不以 RefundCase ID 作为唯一键，否则同一申请的第二次、第三次申诉无法生成独立审核工作项。

### Negotiation

- 每条住客新协商意见（即成功写入的 `COUNTER_PROPOSED` 事件）对应一个 `REFUND_NEGOTIATION_RESPONSE` Task。
- 幂等键以该不可变协商事件 ID 为核心：`refund-negotiation-response:{event_id}`。
- 同一事件重放只返回原 Task；同一 OPEN Negotiation 下新的住客意见有新的事件 ID，因此创建新的 Task。
- 工作人员提交正式方案时，必须通过 QuoteService 创建新的 Quote 版本，并由 NegotiationService 记录引用该 Quote 的 `STAFF_OFFER` 事件。
- Task 完成只表示该轮人工响应已形成并记录，不表示用户已接受，也不表示退款获批或已执行。
- 用户随后拒绝/还价，新的住客响应事件再生成新的 Task。

## 5. Task 完成条件

### Appeal Review Task

不能只凭自由文本摘要完成。完成证据至少包含：

- `appeal_id`
- `reviewer_id`
- `review_decision`：APPROVE / REJECT
- `review_note`
- `evidence_assessment`：逐项说明证据是否可核验、核验结论及来源
- `next_action`：例如创建新报价、维持拒绝、补充材料或升级主管

审核动作应先写入 Appeal 的审核结果及追加事件，再以同一结果完成 Task；任一环节失败时必须返回部分完成状态，允许安全重试，不能伪造审核成功。

### Negotiation Response Task

完成证据至少包含：

- `negotiation_id`
- `source_response_event_id`
- `offer_quote_id` 与 `quote_version`（若本轮提出正式方案）
- `offer_summary`
- `next_action`：等待用户确认 / 继续协商 / 升级主管 / 结束协商
- `staff_actor_id`

如果本轮只需解释或收集信息、没有提出正式报价，必须记录原因与下一动作；金额或实质条款发生变化时必须新建 Quote 版本并重新取得用户确认。Task 完成不能自动接受 Quote 或启动 RefundExecution。

## 6. Ticket 状态与工作台查询

- 原 Ticket 保持 `RESOLVED` / `CLOSED` 等原状态，不因后续申诉或协商变成 PROCESSING。
- follow-up Task 独立保持 OPEN / ACCEPTED / IN_PROGRESS / COMPLETED 等自身状态。
- ServiceWorkflow 对终态 Ticket 继续返回 `ticket_is_terminal`，不执行状态投影；这属于预期行为，不是同步失败。
- 员工工作台必须提供独立的退款待办查询入口，至少支持按部门、Task 状态、RefundCase ID 查询，不能只从“活动 Ticket”列表加载。
- 订单服务历史应同时展示原 Ticket 与后续 Task，并通过 RefundCase ID 归组；在统一 ServiceTimeline 完成前，工作台可先组合读取现有 Appeal、Negotiation、Task 事件，不得把它们伪装成单一事件表。

## 7. 需要同步的测试

1. CLOSED / RESOLVED Ticket 上创建 Appeal Review Task 成功，Ticket 状态不变。
2. 终态 Ticket 上创建普通 Task 仍失败。
3. follow-up Task 缺少 RefundCase ID、RefundCase 不属于该 Ticket、或 Ticket 为 duplicate 时均失败。
4. 同一 Appeal 重放不重复创建 Task；第二次独立 Appeal 创建第二个 Task。
5. 同一 Negotiation 的相同响应事件重放不重复创建 Task；新响应事件创建新 Task。
6. Appeal Task 缺 reviewer / decision / note / evidence assessment 时不能完成。
7. Negotiation Task 缺来源事件、报价引用或下一动作时不能完成（无正式报价的解释型响应必须提供明确原因）。
8. 完成后 Ticket 仍保持原终态；Task 可正常完成并保留事件审计。
9. 工作台按 RefundCase ID 可以查询终态 Ticket 下的 follow-up Task。

## 8. 实施状态（2026-12-25）

已在目标分支实现：

1. Task 新增 `REFUND_APPEAL_REVIEW`、`REFUND_NEGOTIATION_RESPONSE` 类型。
2. Task 继续使用结构化 `refund_case_id` 关联申请；follow-up Task 可挂接已终态 canonical Ticket，但普通 Task 仍被拒绝。
3. Task 幂等键同时校验 Ticket、Task 类型和 RefundCase，避免同键被误用于另一业务对象。
4. 新增 `RefundFollowupTaskCoordinator`，申诉按 appeal_id 幂等建任务，协商按不可变住客响应 event_id 幂等建任务。
5. RefundConversationHandler 在申诉/协商业务记录成功后创建人工 Task；若建任务失败，返回“业务记录已保存、待办待补建”的明确状态，用户重放同一业务请求可安全补建。
6. Appeal 审核要求结构化证据评估，并支持同一审核结果的安全重放。
7. 员工工作台按 Task 的 RefundCase ID 读取具体申请；增加申诉审核证据录入、审核结果记录，以及协商新报价版本创建和人工方案记录。
8. 终态 Ticket 不会因 follow-up Task 状态变化而重开；follow-up Task 仍独立流转。

新增自动化覆盖包括终态 Ticket 后续任务创建、普通 Task 拒绝、RefundCase 关联校验、申诉/协商任务幂等、申诉审核结构化证据，以及对话入口自动派发任务。

尚待完成：

- 住客侧查看新协商报价并接受/拒绝的完整交互。
- 员工工作台更完整的 Appeal / Negotiation 时间线视图。
- 统一 ServiceTimeline / NotificationOutbox。
- 生产级 RBAC、真实通知和真实支付渠道。
- 实际 Codespaces 数据库迁移与浏览器验收。

## 9. 下一阶段实施顺序

1. 完成住客对新 Quote 的查看、接受/拒绝及 Negotiation 状态闭环。
2. 建立 RefundCase 维度的员工/住客服务时间线。
3. 建设 NotificationOutbox 和失败重试。
4. 完成授权边界与角色权限验证。
5. 最后执行真实 Codespaces 数据迁移和端到端浏览器验收。

## 10. 当前不在本设计范围内

- 不重开 Ticket，不修改旧 Task 终态。
- 不自动批准退款、不自动生成或接受报价、不执行支付。
- 不宣称已有生产级 RBAC、实时通知或真实支付渠道能力。
- 不执行真实 Codespaces 数据库迁移；后续如需 schema migration，先备份、检查行数与外键，再由用户按明确指引验证。
