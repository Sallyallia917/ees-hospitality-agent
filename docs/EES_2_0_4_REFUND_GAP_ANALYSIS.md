# EES 2.0.4 退款模块代码差距分析

- 分析基准分支：`feat/ees-2-0-3-refund-workflow`
- 分析对象：当前 GitHub 文件内容；未运行 Codespaces 浏览器验收
- 目标规范：`EES_REFUND_BUSINESS_RULES_AND_STATE_MACHINE_V1.0.md`、`EES_SERVICE_TICKET_TASK_REFUND_RELATIONSHIP_V1.0.md`
- 本文保留最初静态审查基线；下方“实现状态校正”记录后续已完成项与仍未完成的边界。

## 1. 已核对文件

| 文件 | 当前职责 |
|---|---|
| services/refund_policy_evaluator.py | 确定性退款资格及金额计算 |
| services/refund_workflow.py | 创建退款 Ticket、RefundCase 和初始 Task |
| services/refund_case_service.py | RefundCase 与 append-only RefundEvent 持久化 |
| services/conversation_orchestrator.py | 用户对话状态、报价确认和人工转接 |
| services/ticket_service.py | 工单持久化、永久去重、撤回和状态转换 |
| services/task_service.py | 任务持久化、状态转换和 append-only TaskEvent |
| services/service_workflow.py | Task 状态聚合、Ticket 同步、退款核验证据检查 |
| docs/EES_2_0_3_REFUND_OPERATING_MODEL.md | 2.0.3 退款业务说明 |
| app.py | Streamlit 用户/员工演示界面 |

## 2. 关键发现

### P0 — 必须先修正的业务正确性/数据模型问题

#### G-01 入住时间规则与历史政策优先冲突
- 证据：`services/refund_policy_evaluator.py` 在要求历史政策快照前，先对 requested_at >= check_in 返回 NON_REFUNDABLE。
- 现有 2.0.3 文档和 PR #23 也把该行为列为已实现规则。
- 风险：即使订单历史政策允许某种退款，系统仍可能先行拒绝；违反 BR-01/BR-02。
- 改造：移除通用的“已过入住时间即不可退款”捷径；先验证订单状态与历史政策，再由历史政策窗口及合法业务规则判断。若订单时间/政策不完整，转人工。
- 验收：同样的过入住时间订单，分别用不同历史政策快照测试；结果必须由历史政策决定，不能由固定时间保护规则覆盖。

#### G-02 RefundCase 与 Ticket 一对一，无法承载再次申请
- 2.0.4 初步实现：RefundCase 新增 application_no、parent_refund_case_id、idempotency_key；同一 Ticket 可在前案终结后创建新申请，活动申请阻止并发新申请；get_by_ticket 返回最新申请，list_by_ticket 返回完整历史。
- 新增显式 SQLite 迁移脚本，备份后重建 refund_cases，保留 RefundCase/RefundEvent 记录并执行外键核验。旧数据库必须先运行迁移，服务不会静默改写旧表。
- 已完成：Task 增加 nullable refund_case_id；创建时校验 RefundCase 存在且属于同一 Ticket；ServiceWorkflow 按精确 RefundCase 解析退款核验任务。跨申请服务时间线仍待完成。
- 证据：`refund_case_service.py` 的 refund_cases.ticket_id 定义为 UNIQUE；`ticket_service.py` 对 booking_id + issue_type 做永久 canonical 去重；`refund_workflow.py` 每次提交先复用 Ticket，再按 ticket_id 取已有 RefundCase。
- 风险：同一订单同类问题再次申请可能返回旧 RefundCase/旧 Task，不能独立记录新申请、再次人工复核和累计金额。
- 改造：保留 Booking+issue_type 的 canonical Ticket；移除 RefundCase.ticket_id UNIQUE；新增申请级 idempotency_key/application_no/parent_refund_case_id；每次新申请创建新 RefundCase 并关联既有 Ticket；同一未结束申请重放返回原记录。
- 验收：同一订单先后创建两次退款申请，得到一个 canonical Ticket、两个 RefundCase、独立事件与任务；相同幂等键重放不新增记录。

#### G-03 缺少 Quote 独立实体与报价有效期
- 2.0.4 初步实现：新增 `refund_quotes` 与追加式 `refund_quote_events`；每个 RefundCase 的报价版本唯一递增，金额、币种、计算快照、政策快照引用、规则版本和有效期持久化。报价财务条款由数据库触发器保护为不可变；用户接受/拒绝与过期均追加事件；新版本需提供变更原因并将前一有效/已接受报价标记为 SUPERSEDED。
- 当前边界：报价服务尚未接入对话 orchestrator；人工复核与用户端报价确认的端到端联动待后续实现。报价变更与已有执行授权的协调仍需补强。
- 证据：`conversation_orchestrator.py` 将 refund_quote 保存在当前对话 context，并在用户确认时重新计算；RefundCase 创建时只保存 decision_json。
- 风险：报价版本、过期、人工改价、用户接受/拒绝和旧报价无法形成可靠持久审计；会话丢失可能影响状态恢复。
- 改造：新增 refund_quotes；报价版本不可覆盖；保存 expires_at、规则版本、政策快照引用、计算细节和用户决策。过期只提示并记事件，不自动重算或创建新申请。
- 验收：报价过期后不生成新报价、不创建任务；用户重新申请时产生新 RefundCase/新 Quote；旧报价可查询。

#### G-04 缺少 RefundExecution 独立实体与支付渠道状态机
- 2.0.4 初步实现：新增 `refund_executions`，每次执行尝试独立编号、幂等键和 append-only 事件；要求关联已接受 Quote；支持 NOT_SUBMITTED、SUBMITTING、SUBMITTED、PROCESSING、UNKNOWN、SUCCEEDED、FAILED、CANCELLED 的受控转换；成功必须提供渠道凭证，明确失败必须提供失败证据；活动或未知执行阻止创建新尝试。
- 当前边界：仅为模拟执行状态持久化，不连接支付渠道；尚未完成授权角色校验、累计退款并发额度锁、渠道对账服务和真实撤销/提交互斥。
- 证据：当前 `APPROVED_FOR_MANUAL_REFUND -> REFUND_RECORDED`；员工在 app.py 中手工登记外部退款金额与凭证。没有独立 execution 表、渠道请求 ID、提交状态、UNKNOWN、重试记录或原子撤销保护。
- 风险：无法判断是否已提交渠道，不能安全处理提交前撤销、提交后撤销意愿、渠道失败和重复执行。
- 改造：新增 refund_executions，状态至少包括 NOT_SUBMITTED、SUBMITTING、SUBMITTED、PROCESSING、UNKNOWN、SUCCEEDED、FAILED、CANCELLED；每次尝试独立记录；服务端事务/锁控制撤销与提交并发。
- 验收：NOT_SUBMITTED 可原子撤销；SUBMITTING/UNKNOWN 不能直接撤销或重试；FAILED 先重新核验后由授权人员决定新尝试；SUCCEEDED 有凭证才登记完成。

#### G-05 人工审批、协商、申诉缺少独立领域对象和状态
- 2.0.4 初步实现：新增 `refund_appeals` 与 append-only `refund_appeal_events`；申诉仅允许在 RefundCase 已拒绝后提交；每次申诉独立编号，必须提供非空新证据，且证据/事实指纹不能与该申请历史申诉重复；同一时间只允许一笔活动申诉；幂等键防止重复提交；人工审核结果和理由追加留痕。
- 当前边界：Appeal/Negotiation 已接入 ConversationOrchestrator 的住客后续对话入口；申诉会校验本人归属及 REJECTED 状态，协商会校验最新 Quote 已被拒绝。员工工作台报价创建/协商处理、Appeal/Negotiation Task 自动生成仍未完成；审核人身份目前是 actor 字段，不构成生产级 RBAC。
- 证据：RefundCaseService 仍负责退款申请主状态；Appeal/Negotiation 已拆分为独立服务，并通过 RefundConversationHandler 接入住客后续对话，但未形成工作台 Task 闭环。
- 风险：多次申诉、逐次证据、审批人权限、人工最终方案、用户拒绝后协商都只能挤入 decision_json 或覆盖状态。
- 改造：新增 refund_appeals；Quote 保存人工批准方案；人工协商以 ServiceEvent + Task/Negotiation 记录；原审批和拒绝记录不可覆盖。
- 验收：同一 RefundCase 多次申诉可独立追踪；用户拒绝人工最终报价时不执行退款并创建人工协商待办。

### P1 — 服务闭环、审计和人工协同

#### G-06 服务历史分散，缺少统一 ServiceTimeline
- 证据：Ticket history 存在 history_json；Task 使用 task_events；RefundCase 使用 refund_events；对话上下文存于 context；没有统一跨实体事件查询。
- 风险：人工需要分别查看多个对象，难以快速还原用户服务处理记录；部分对话状态不一定长期持久。
- 改造：新增 service_events 统一事件索引/审计层，保留旧事件表；按 Booking 聚合 Ticket、RefundCase、Quote、Appeal、Task、Execution 和用户反馈。
- 验收：人工工作台能按时间线看到原始用户表达、AI 结构化判断、报价、用户决策、审批、任务、渠道状态和通知。

#### G-07 缺少实时人工通知及可靠投递
- 证据：本次核对的工作流和服务文件未发现 NotificationOutbox 或独立通知投递服务；当前员工工作台主要通过读取任务列表呈现。
- 风险：用户撤销、申诉、报价异议、渠道未知/失败等关键反馈无法保证实时到达人工。
- 改造：新增 notification_outbox；关键 ServiceEvent 与待投递通知同事务写入；投递状态、幂等键、重试次数和错误可追踪。Demo 先做工作台待办刷新模拟。
- 验收：关键事件创建人工待办；模拟投递失败后可重试且不重复生成业务事件。

#### G-08 任务类型不足以覆盖新退款流程
- 当前状态：Task 已有 nullable refund_case_id 关联；任务类型尚未扩展至申诉、执行、证据收集、渠道对账和协商。具体任务生成/完成条件与工作台接入仍待实现。
- 改造：新增 REFUND_MANUAL_REVIEW、REFUND_EVIDENCE_COLLECTION、REFUND_EXECUTION、REFUND_APPEAL_REVIEW、REFUND_NEGOTIATION、REFUND_CHANNEL_RECONCILIATION；Task 增加 refund_case_id。
- 验收：任务明确归属 RefundCase，完成条件按任务类型校验，不以自由文本摘要代替证据。

#### G-09 Ticket 状态聚合需要纳入多 RefundCase
- 当前状态：Task 已同时保存 ticket_id 与 nullable refund_case_id；ServiceWorkflow 的退款核验路径可按精确 RefundCase 匹配。Ticket 聚合状态仍按 Ticket 下全部任务投影，尚未建立按 RefundCase 维度的统一服务时间线与完整状态投影。
- 改造：Task 同时关联 Ticket 和 RefundCase；Ticket 状态投影综合所有活动 RefundCase、任务及用户反馈。存在已提交渠道后的撤销请求时，Ticket 不可被错误标记为 CANCELLED/RESOLVED。
- 验收：旧 RefundCase 已结束、新 RefundCase 处理中时，Ticket 保持服务处理中；单个 Task 完成不能关闭整个 Ticket。

#### G-10 角色字段不等于生产级 RBAC
- 证据：TaskService 要求 actor_id/actor_role，但角色字段本身并未构成权限矩阵；app.py 明确提示 Demo PIN 仅为本地原型隔离。
- 风险：无法保证普通客服、审核人员、财务和主管只能执行各自授权动作。
- 改造：服务端统一 PermissionService/RBAC，按动作、岗位、额度、组织范围校验；审批和执行职责分离。
- 验收：无权角色调用服务 API 也必须被拒绝，不能只隐藏按钮。

### P2 — 规则健壮性与产品呈现

#### G-11 退款金额计算需加强异常和累计退款校验
- 证据：Evaluator 使用 paid_amount、already_refunded_amount 计算剩余可退；当前数据快照在 RefundCase 创建时固化。
- 风险：重复申请时旧快照可能不反映之后已成功的退款；优惠分摊、累计执行金额、并发申请和舍入策略还需统一。
- 改造：新申请时读取权威累计退款事实；执行前再次校验剩余可退上限；将已成功 RefundExecution 汇总与支付渠道对账。
- 验收：多次退款累计不得超过实付及政策允许金额；并发申请不能超额执行。

#### G-12 现有退款文档和 PR 描述需要同步修订
- 证据：`docs/EES_2_0_3_REFUND_OPERATING_MODEL.md` 和 PR #23 仍声明“入住时间已过直接 NON_REFUNDABLE”。
- 风险：文档、PR 描述与已确认产品规则冲突。
- 改造：在 2.0.4 设计/实现中同步更新规范、测试矩阵和 PR 说明；保留 2.0.3 历史记录，不篡改已发布的历史说明。
- 验收：所有当前规范统一引用 BR-01 的历史政策优先原则。

## 3. 建议实施顺序

### 2.0.4-A 领域模型与数据迁移
1. 先增加 Quote、Appeal、Execution、ServiceEvent、NotificationOutbox 表。
2. 增加 Task.refund_case_id 和申请级幂等字段。
3. 安全迁移 RefundCase.ticket_id UNIQUE，保留所有既有记录。
4. 建立统一服务历史查询接口。

### 2.0.4-B 规则引擎与状态机
1. 修正历史政策判断顺序。
2. 实现 Quote 版本、过期和用户决策。
3. 实现重复申请、多次申诉、人工协商。
4. 实现渠道执行状态、失败重试、撤销并发保护。
5. 加入服务端权限校验。

### 2.0.4-C 人工协同与界面
1. 事件触发待办和 Outbox 通知。
2. 工作台展示订单完整服务时间线。
3. 展示每次退款申请、报价、申诉、执行和任务的关联关系。
4. 用户端提供报价过期、协商、申诉和撤销状态反馈。

## 4. 验收场景基线

1. 已过入住时间但历史政策允许部分退款：按历史政策计算，不得直接拒绝。
2. 历史政策快照缺失：转人工，不臆测。
3. 同一订单两次独立退款申请：一个 canonical Ticket、两个 RefundCase。
4. 同一申请重复提交：幂等返回，不重复建单。
5. 报价过期：提示过期，不自动重算或创建任务。
6. 用户接受报价后、渠道未提交时撤销：原子撤销成功。
7. 渠道提交中/未知时撤销：记录意愿并通知人工，不直接撤销。
8. 特殊退款拒绝后多次申诉：每次独立记录。
9. 用户拒绝人工最终方案：转人工协商，不执行退款。
10. 渠道明确失败：重新核验并经授权后创建新执行尝试。
11. 渠道 UNKNOWN：先查询/对账，不盲目重试。
12. 用户关键反馈：ServiceEvent 和 NotificationOutbox 均有记录。
13. 人工无权限审批：服务端拒绝。
14. 多次退款累计金额：不得超过可退上限。
15. Task 完成但退款未成功：RefundCase 不得标记 REFUND_RECORDED。

## 5. 现阶段不可宣称的能力

- 不具备真实支付渠道提交、撤销、对账或到账查询。
- 不具备生产级实时消息推送；Outbox/工作台待办仍待实现。
- Quote、RefundExecution、Appeal、Negotiation 已有第一版独立持久化模型。Appeal/Negotiation 已接入住客对话入口；初始报价仍走旧的 context 试算确认路径，QuoteService 尚未成为初始报价的端到端数据源；员工工作台、任务闭环、生产级权限与渠道对账仍待实现。
- Demo PIN 不等于生产级 RBAC。
- 当前 CI 通过不代表 Codespaces 浏览器端到端验收通过。

## 实现状态校正（2026-12-23）

- 已实现并由自动化测试覆盖：Task.refund_case_id 关联、RefundCase 级任务匹配、Quote、RefundExecution、Appeal 与 Negotiation 的第一版独立持久化模型。
- Negotiation 只在用户拒绝某个已持久化 Quote 后开启；每次人工新方案引用新 Quote 版本；用户拒绝/还价继续保持协商开启；接受必须先由 QuoteService 记录接受。
- 已完成部分：ConversationOrchestrator 可接收本人 RefundCase 的申诉与协商消息；申诉仅在 REJECTED 状态受理，协商仅在最新 Quote 已 DECLINED 时建立。仍未完成：初始 QuoteService 对话集成、员工工作台报价/协商操作、申诉/协商 Task 自动生成、统一 ServiceTimeline、NotificationOutbox、生产 RBAC、支付渠道对账与累计退款并发控制。
- 本文件中早期“尚未实现”的描述是审查时点记录；以本节和当前代码为准。
