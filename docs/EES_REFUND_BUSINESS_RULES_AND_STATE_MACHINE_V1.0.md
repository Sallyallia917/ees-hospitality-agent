# EES 退款业务规则与状态机规范 V1.0

- 状态：业务规则冻结基线（用于 2.0.4 设计，不代表代码已实现）
- 适用范围：EES 民宿/酒店订单取消与退款服务
- 当前执行边界：合成数据和本地演示；不连接真实 PMS/OTA 或支付渠道，不实际划转资金
- 依据：产品讨论中已确认的 BR-01 至 BR-13

## 1. 产品目标与边界

EES 的目标不是让 AI 自由决定退款，而是在订单事实、订单成立时的历史政策、确定性规则、用户授权和人工权限约束下，协同完成退款服务流程。

AI 可以：
- 识别退款诉求、提取原因、追问缺失信息；
- 读取经授权的订单与服务历史；
- 调用确定性规则计算退款资格和金额；
- 解释政策与报价，收集用户确认、异议、撤销和申诉；
- 形成结构化交接摘要并触发人工待办。

AI 不可以：
- 用当前政策替代历史政策；
- 推测缺失政策、支付凭证或退款金额；
- 自行批准政策例外或越权修改报价；
- 把用户确认报价等同于支付授权；
- 把任务完成或员工登记等同于真实到账；
- 在支付渠道状态未知时盲目重试或承诺撤销成功。

## 2. 统一术语

| 对象 | 定义 |
|---|---|
| Booking | 订单及支付事实，包含订单成立时确认的政策快照 |
| Ticket | 用户可追踪的服务工单/服务线程，承载同一订单问题的连续服务历史 |
| RefundCase | 一次独立退款申请及其业务处理生命周期 |
| Quote | 某次退款判断或人工审批后形成的不可覆盖报价版本 |
| Appeal | 用户针对拒绝或处理结论提出的一次独立申诉 |
| Task | 分配给人工岗位的具体执行工作 |
| RefundExecution | 一次支付渠道退款提交及结果记录 |
| ServiceEvent | 跨订单、工单、退款、任务、报价、申诉和执行的追加式服务事件 |
| NotificationOutbox | 待投递给人工工作台的通知事件及投递状态 |

## 3. 规则总表

### BR-01 订单历史政策优先
1. 退款资格以订单成立时用户确认的取消政策快照为主要依据。
2. 当前商家政策不得直接覆盖历史订单政策。
3. 法律法规等强制性要求优先适用。
4. 历史政策快照缺失、冲突、无法验证或版本身份不完整时，进入人工核验，不得推断。
5. 历史政策快照不可静默修改；后续协商作为新事件及新审批依据记录。

建议快照字段：policy_snapshot_id、policy_id、policy_version、policy_content/windows、timezone、applicable_from、applicable_to、confirmed_at、confirmation_source、snapshot_hash、booking_id。

### BR-02 退款资格与金额
1. 先校验订单归属、订单状态、历史政策快照、实付金额、币种、历史退款、特殊约定和申请时间。
2. 不得仅因当前时间已超过入住时间就直接拒绝；必须按订单历史政策及订单事实判断。
3. 金额由确定性规则计算，不由 LLM 自由生成。
4. 金额以最小货币单位存储；核验优惠分摊、违约金、已退款金额、舍入和剩余可退上限。
5. 证据不完整或冲突时，金额为 null/待核验，不得默认 0。
6. 建议决策字段：decision、reason_code、reason_detail、policy_snapshot_id、policy_version、paid_amount、refunded_amount、penalty_amount、refundable_amount、currency、evidence_status、evaluated_at、rule_version。

### BR-03 特殊退款理由
1. 特殊理由必须转人工；AI 只负责识别、解释、收集证据和交接。
2. 用户明确授权人工复核后，创建相应人工任务。
3. 授权审核人员根据证据、政策和岗位权限决定是否批准例外。
4. 必须记录例外原因、证据、审批人、权限范围、批准金额/方案和时间。
5. 人工审批不等于用户授权执行；批准方案仍需用户确认。

### BR-04 再次申请退款
1. 同一申请尚未结束时，重复提交相同诉求应幂等识别，不重复创建业务对象。
2. 原申请结束后，用户可以提出新的退款申请。
3. 新申请必须人工复核，并关联此前该订单全部相关服务记录。
4. 新申请形成新的 RefundCase；历史 RefundCase 不覆盖、不复用为当前申请。
5. 重复申请必须重新核验累计已退款金额和剩余可退上限。

### BR-05 报价发生实质变化
1. 报价金额或实质条款变化时，必须转人工复核。
2. 新报价形成新版本，保留旧版本、差异和变化原因。
3. 若原报价已确认但尚未提交支付渠道，报价变化应暂停原执行授权。
4. 人工复核形成最终方案后，必须重新向用户展示并取得确认。
5. 无关元数据变化不构成报价变化。

### BR-06 特殊退款被拒绝后的申诉
1. 用户可以多次申诉，不设置固定次数上限。
2. 每次申诉需提供新证据、新事实或明确复核理由。
3. 无新增依据的重复申诉仍记录；可说明不予重复受理，必要时升级主管。
4. 每次申诉建立独立 Appeal，关联原 RefundCase 和之前申诉。
5. 原审批结论不得覆盖；复核通过后形成新报价并重新取得用户确认。

### BR-07 用户确认报价后的撤销
1. 用户确认报价后、支付渠道提交前，可以提出撤销。
2. 服务端必须核验 RefundExecution 状态；只有确认 NOT_SUBMITTED 时才允许撤销。
3. SUBMITTING、UNKNOWN 或其他不确定状态不能按“未提交”处理；必须先查询/对账。
4. 撤销请求与渠道提交可能并发，必须由服务端事务、锁或等效机制保证只有一方先取得执行权。
5. 撤销成功后取消尚未执行的待办/任务并追加事件；不得删除历史报价和用户确认记录。

### BR-08 人工批准后再次取得用户确认
1. 人工批准特殊退款或调整金额后形成新的最终报价版本。
2. 必须向用户展示最终批准金额、扣款金额、计算依据和限制条件。
3. 用户明确确认后才允许进入后续核验/执行。
4. 人工审批不能替代用户授权。
5. 用户不接受方案时，进入 BR-11 人工协商。

### BR-09 支付渠道失败后的重试
1. 渠道明确失败后，先重新核验失败原因、订单累计已退款金额和剩余可退上限。
2. 由具备权限的人员决定是否重试；不允许无限自动重试。
3. 每次重试创建独立 RefundExecution，保留失败记录。
4. 使用幂等键防止同一退款重复提交。
5. 渠道状态 UNKNOWN/SUBMITTING 时先查询或对账，不得盲目重试。

### BR-10 报价过期
1. 报价包含有效期和 expires_at。
2. 过期后不自动重新计算、不自动生成新报价或退款申请。
3. 向用户提示报价已过期，并记录过期事件。
4. 用户仍需退款时，由用户重新发起申请，进入新的资格判断。
5. 旧报价及用户决策记录永久保留。

### BR-11 用户不接受人工最终方案
1. 用户可以继续协商，不因拒绝最终方案自动关闭服务沟通。
2. 记录用户原始反馈、拒绝原因和时间。
3. 当前方案标记为未接受，不进入执行。
4. 创建/更新人工协商待办，由人工处理。
5. 新方案必须符合政策和审批权限；实质金额/条款变化形成新 Quote 版本并重新取得用户确认。

### BR-12 完整服务历史
1. 保留所有申请、判断、报价、确认、拒绝、撤销、申诉、协商、审批、任务、支付执行及用户反馈。
2. 记录用户原始表达与 AI 结构化提取结果，二者分开保存。
3. 每条事件包含 event_id、event_type、occurred_at、recorded_at、actor_type、actor_id、source_channel、booking_id 及相关业务对象 ID。
4. 采用追加式事件，不覆盖历史结论。
5. 人工接手时展示结构化摘要、原始对话、证据、历史处理、当前状态及下一步待办。
6. 访问必须校验用户归属和员工权限；内部备注、他人数据不得泄露给用户。

### BR-13 已提交支付渠道后的撤销请求
1. 已提交支付渠道后不允许直接撤销渠道请求。
2. 记录用户撤销意愿、原始表达、时间、当前 RefundExecution 和渠道状态。
3. 实时创建人工待办并通知人工工作台。
4. 向用户说明已进入渠道处理阶段，系统不能保证拦截。
5. 人工核实渠道状态并决定后续沟通/处理；不得承诺渠道可撤回。

## 4. 状态模型

### 4.1 RefundCase 主状态
推荐状态：
- REQUESTED
- EVALUATING
- AWAITING_USER_CONFIRMATION
- AWAITING_MANUAL_REVIEW_CONSENT
- MANUAL_REVIEW
- AWAITING_VERIFICATION
- VERIFICATION_BLOCKED
- VERIFICATION_COMPLETED
- AWAITING_REFUND_EXECUTION
- REFUND_EXECUTION_FAILED
- REFUND_RECORDED
- REJECTED
- CANCELLED
- EXPIRED

注意：
- Appeal 使用独立状态，不将原 REJECTED RefundCase 改回 REQUESTED。
- Quote 的有效/过期/接受状态由 Quote 自身管理。
- 渠道执行状态由 RefundExecution 管理；RefundCase 主状态只反映业务汇总结果。
- REFUND_RECORDED 仅在有明确真实退款凭证/渠道成功结果时成立。

### 4.2 RefundCase 主要转换
- REQUESTED -> EVALUATING
- EVALUATING -> AWAITING_USER_CONFIRMATION（符合普通退款条件并形成报价）
- EVALUATING -> REJECTED（政策证据充分且不可退款）
- EVALUATING -> AWAITING_MANUAL_REVIEW_CONSENT（证据不足、特殊理由、重复申请等）
- AWAITING_USER_CONFIRMATION -> AWAITING_VERIFICATION（报价未过期且用户确认）
- AWAITING_USER_CONFIRMATION -> AWAITING_MANUAL_REVIEW_CONSENT（用户拒绝/提出异议）
- AWAITING_USER_CONFIRMATION -> EXPIRED（报价过期；不自动重算）
- AWAITING_USER_CONFIRMATION -> CANCELLED（用户撤销且未提交渠道）
- AWAITING_MANUAL_REVIEW_CONSENT -> MANUAL_REVIEW（用户明确授权）
- MANUAL_REVIEW -> AWAITING_USER_CONFIRMATION（人工形成最终报价，等待用户确认）
- MANUAL_REVIEW -> REJECTED（人工拒绝；允许创建 Appeal）
- AWAITING_VERIFICATION -> VERIFICATION_BLOCKED（证据不足）
- AWAITING_VERIFICATION -> VERIFICATION_COMPLETED（核验通过）
- VERIFICATION_COMPLETED -> AWAITING_REFUND_EXECUTION（用户授权仍有效且执行前检查通过）
- AWAITING_REFUND_EXECUTION -> REFUND_EXECUTION_FAILED（渠道明确失败）
- AWAITING_REFUND_EXECUTION -> REFUND_RECORDED（渠道明确成功且记录凭证）
- REFUND_EXECUTION_FAILED -> AWAITING_REFUND_EXECUTION（重新核验并获授权后创建新的执行尝试）
- 任何允许协商的阶段收到用户异议时，转入人工协商待办；不抹除之前状态事件。

### 4.3 Quote 状态
DRAFT -> PRESENTED -> ACCEPTED / DECLINED / EXPIRED / SUPERSEDED。
- 每次报价不可覆盖，版本递增。
- expires_at 到期后只标记 EXPIRED 并通知用户。
- ACCEPTED 只代表用户接受报价，不代表支付渠道已提交。

### 4.4 Appeal 状态
SUBMITTED -> UNDER_REVIEW -> APPROVED / REJECTED / NOT_ACCEPTED_FOR_DUPLICATE_REVIEW。
- Appeal 可多次创建。
- 每条 Appeal 关联原 RefundCase、前序 Appeal（如有）、用户理由和证据。
- 无新增依据的申诉仍留痕；是否升级主管按权限策略决定。

### 4.5 RefundExecution 状态
NOT_SUBMITTED -> SUBMITTING -> SUBMITTED -> PROCESSING -> SUCCEEDED。
异常分支：
- SUBMITTING -> UNKNOWN（提交结果不确定，先查询/对账）
- UNKNOWN -> SUBMITTED / PROCESSING / SUCCEEDED / FAILED（仅依据渠道查询结果）
- SUBMITTED/PROCESSING -> FAILED（渠道明确失败）
- FAILED -> 新建下一条执行尝试，不覆盖原记录
- NOT_SUBMITTED 可在原子撤销成功后取消执行意图
- SUBMITTED、PROCESSING、UNKNOWN 不允许直接撤销
- SUCCEEDED 不可撤销

当前项目不接真实支付接口；上述渠道状态仅可作为模拟状态和证据模型，不得声称真实执行。

### 4.6 Task 状态
OPEN -> ACCEPTED -> IN_PROGRESS -> BLOCKED / PENDING_REVIEW / COMPLETED / CANCELLED。
- 任务完成必须满足该任务类型的结构化证据要求。
- 人工审批与财务执行任务分离。
- Task COMPLETED 不等于 RefundCase 已完成或退款到账。

### 4.7 Ticket 状态
SUBMITTED、ASSIGNED、PROCESSING、PENDING_USER、ESCALATED、RESOLVED、CANCELLED、CLOSED。
- Ticket 是服务线程；状态是关联工作聚合后的服务视图。
- 一个 Task 完成不能单独推断 Ticket 已解决。
- 只有相关业务已形成明确结果、用户已获通知、没有未完成的必要任务时，才可 RESOLVED。
- 已提交渠道后的撤销请求应生成高优先级人工待办，不可把 Ticket 直接标记为已取消。

## 5. 人工权限边界

| 角色 | 可执行动作 | 禁止事项 |
|---|---|---|
| AI | 意图识别、资料收集、规则调用、解释、记录、通知触发 | 政策例外审批、越权改金额、伪造凭证、直接资金操作 |
| 普通客服 | 补充资料、沟通、创建待办、记录协商 | 超出岗位授权的例外批准 |
| 授权审核人员 | 按额度/规则审批例外、调整方案、复核申诉 | 超出本人授权范围审批 |
| 财务人员 | 核验支付事实、执行或登记退款、核对渠道结果 | 修改历史政策或替代审批 |
| 主管 | 升级复核、处理重复申诉和争议 | 无证据覆盖历史审计记录 |

权限必须由服务端验证，不能仅靠隐藏 UI 控件。当前 Demo PIN 不构成生产级 RBAC。

## 6. 人工通知要求

以下事件应实时进入人工待办/通知队列：
- 用户明确请求人工复核；
- 特殊退款、重复退款申请；
- 用户提出申诉、协商或新证据；
- 报价实质变化；
- 用户在已提交渠道后提出撤销；
- 渠道状态 UNKNOWN、明确失败或执行异常；
- 历史政策缺失、冲突或订单/支付数据不完整。

通知至少包含：event_id、priority、booking_id、ticket_id、refund_case_id、event_type、guest_message_excerpt、service_summary、current_state、required_action、created_at、delivery_status、retry_count。
通知投递采用 Outbox 模式，失败可重试且幂等；事件已记录与通知已送达是两个不同状态。

## 7. 核心验收原则

1. 不以当前政策替代历史政策。
2. 不以 LLM 文本输出替代规则计算。
3. 不以人工审批替代用户确认。
4. 不以用户确认替代支付渠道提交/执行。
5. 不以 Task 完成替代退款成功。
6. 不以渠道未知状态当作失败或未提交。
7. 所有用户反馈与人工动作可追溯。
8. 同一订单可保留多次独立 RefundCase，不丢失历史。
9. 人工通知失败可重试，业务事件不丢失。
10. Demo 的模拟执行不得包装为真实支付集成。
