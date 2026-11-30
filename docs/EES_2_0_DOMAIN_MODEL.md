# EES 2.0 Domain Model — Ticket / Task / Event

## 1. 领域边界

- **Ticket：** 住客提出的一项服务请求或问题，是服务流程的聚合根。
- **Task：** 为处理 Ticket 而拆分的部门执行工作。一个 Ticket 可以有多个 Task。
- **Event：** 对 Ticket/Task 发生的业务事实，采用追加写入方式记录。
- **Feedback：** 住客对处理结果的反馈，不能与员工提交的处理结果混为一谈。

当前系统已存在 Ticket 表和 `history_json`。本设计要求增量迁移，保留现有 Ticket ID 和历史内容；新事件表作为后续权威审计记录，不在迁移时删除旧历史。

## 2. 实体建议

### Ticket
| 字段 | 类型/约束 | 说明 |
|---|---|---|
| ticket_id | PK | 沿用现有 ID |
| guest_id | NOT NULL | 住客身份 |
| booking_id | nullable/index | 关联订单；非订单型咨询可为空 |
| category | NOT NULL | 一级业务类别 |
| issue_type | NOT NULL/index | 具体问题类型 |
| description | NOT NULL | 住客请求摘要 |
| priority | NOT NULL | LOW/NORMAL/HIGH/URGENT |
| status | NOT NULL/index | Ticket 生命周期状态 |
| created_at / updated_at | NOT NULL | UTC 时间 |
| idempotency_key | UNIQUE | 请求幂等键 |
| operation_id | nullable/index | 对话操作标识 |
| resolution_summary | nullable | 员工处理结果摘要 |
| version | integer | 可选乐观锁版本 |

### Task
| 字段 | 类型/约束 | 说明 |
|---|---|---|
| task_id | PK | 任务 ID |
| ticket_id | FK NOT NULL | 所属 Ticket |
| task_type | NOT NULL | 如 REPAIR/CLEANING/FRONT_DESK_REVIEW |
| department | NOT NULL | 责任部门 |
| assignee_id | nullable | 处理人 |
| title | NOT NULL | 任务标题 |
| description | NOT NULL | 执行说明 |
| priority | NOT NULL | 任务优先级 |
| status | NOT NULL | 任务状态 |
| due_at | nullable | 演示 SLA 截止时间 |
| result_summary | nullable | 执行结果 |
| created_at / updated_at | NOT NULL | UTC 时间 |
| idempotency_key | UNIQUE | 任务创建幂等键 |

### TicketEvent / TaskEvent
建议统一事件结构或分别建表：
- event_id（PK）
- aggregate_type（TICKET/TASK）
- aggregate_id
- event_type
- from_status / to_status
- actor_id
- actor_role
- payload_json
- created_at

事件采用 append-only；业务更新与事件写入在同一数据库事务中完成。事件 payload 不应存放不必要的个人敏感信息。

### Feedback
- feedback_id（PK）
- ticket_id（FK）
- guest_id
- outcome（RESOLVED / NOT_RESOLVED）
- rating（nullable）
- comment（nullable）
- created_at

## 3. 状态机建议

### Ticket 状态
沿用现有状态以降低迁移风险：
- SUBMITTED：已提交，等待受理
- ASSIGNED：已分派/受理
- PROCESSING：处理中
- PENDING_USER：等待住客补充/确认
- ESCALATED：升级人工/管理者
- RESOLVED：员工已提交解决结果，等待住客反馈或规则判定
- CLOSED：已关闭归档
- CANCELLED：住客撤回或请求取消

关键规则：
- 创建 Ticket 初始为 SUBMITTED。
- 存在未完成 Task 时，不允许仅因某个 Task 完成而关闭 Ticket。
- 所有必要 Task 完成后，Ticket 可进入 RESOLVED。
- 住客反馈 NOT_RESOLVED 时，Ticket 返回 PROCESSING 或进入人工复核。
- 住客反馈 RESOLVED 后，Ticket 才可 CLOSED；超时自动关闭暂不纳入 P0。
- CANCELLED/CLOSED 不允许普通员工直接重新打开；重新开启应走明确的 reopen 用例和审计事件。
- Ticket 取消时：无关联 Task 可直接取消；仅存在 OPEN（未接单）Task 时，Ticket 与这些 Task 在同一事务中取消并写入 TaskEvent；存在 ACCEPTED、IN_PROGRESS、BLOCKED、PENDING_REVIEW 或其他非终态 Task 时，返回 manual_review_required，不改变 Ticket/Task 状态，转人工确认。
- 取消记录保留操作人、时间和原因。当前 Ticket 侧审计仍写入 history_json，Task 侧审计写入 append-only task_events；尚未实现统一 TicketEvent 表。

### Task 状态
- OPEN：待接单
- ACCEPTED：已接单
- IN_PROGRESS：处理中
- BLOCKED：受阻/等待依赖
- PENDING_REVIEW：等待复核
- COMPLETED：已完成
- CANCELLED：已取消

关键规则：
- OPEN → ACCEPTED → IN_PROGRESS → COMPLETED。
- IN_PROGRESS 可转 BLOCKED 或 PENDING_REVIEW。
- BLOCKED 解除后回到 ACCEPTED/IN_PROGRESS。
- 任务完成必须提供 result_summary。
- 转派必须记录原处理人与新处理人。
- 已完成任务不允许普通更新覆盖历史。

## 4. 聚合与一致性规则

1. Ticket 是服务请求聚合根；Task 不可脱离 Ticket 独立存在。
2. 一个 Ticket 可以拆分多个 Task；例如“房间卫生差且空调故障”可按业务规则拆为保洁与维修任务，但必须先判断是否应归为一个投诉 Ticket 或两个独立请求，不能仅凭模型输出拆单。
3. 创建 Ticket 和首批 Task 应在同一事务中完成。
4. Task 创建、状态变化与事件写入应保持原子性。
5. 同一 Task 的重复创建由 idempotency_key 防重。
6. Ticket 去重沿用现有 booking_id + issue_type 活跃唯一约束；是否支持无 booking_id 的去重需另行定义。
7. Task 完成不自动表示 Ticket 已解决。
8. 住客反馈必须校验 Ticket 所有权。

## 5. 权限矩阵（MVP）

| 角色 | Ticket | Task |
|---|---|---|
| Guest | 读取本人；提交本人反馈；撤回未受理请求 | 不直接读取内部任务字段 |
| Front Desk | 读取授权门店 Ticket；创建/协调 Task | 查看并分派授权部门任务 |
| Engineer | 查看与维修相关的授权 Ticket 摘要 | 查看/接单/处理维修任务 |
| Housekeeping | 查看与保洁相关的授权 Ticket 摘要 | 查看/接单/处理保洁任务 |
| Manager | 查看授权门店范围内 Ticket/Task | 转派、升级、复核；不得绕过审计 |

授权必须在 Use Case/Service 层执行。Streamlit 隐藏控件仅属于展示层控制，不构成安全边界。当前演示 PIN 不等于真实身份认证。

## 6. 迁移策略

1. 备份演示数据库。
2. 先执行 schema migration，新增 tasks、ticket_events、task_events、feedback 表。
3. 保留现有 tickets 表、主键、history_json 和 metadata_json。
4. 回填新字段时使用确定性映射；无法可靠推断的字段留空，不编造部门/处理人。
5. 迁移完成后验证行数、主键、外键、旧记录读取与唯一索引。
6. 采用兼容层让旧 Ticket API 在迁移期继续工作。
7. 新事件从迁移后开始记录；不伪造历史事件。

## 7. 需要新增的测试

- Ticket 创建与现有去重规则回归。
- 一个 Ticket 创建多个 Task。
- Task 必须引用有效 Ticket。
- Ticket + Task + Event 原子事务及失败回滚。
- Task 幂等与并发创建。
- Task 状态机所有允许/禁止转换。
- 员工跨部门越权读取/更新拒绝。
- 住客跨用户 Ticket 读取/反馈拒绝。
- Task 完成但仍有未完成 Task 时 Ticket 不可解决。
- 全部 Task 完成后 Ticket 进入 RESOLVED。
- 住客 NOT_RESOLVED 反馈触发重新处理。
- 数据库迁移不丢失旧 Ticket 数据。
