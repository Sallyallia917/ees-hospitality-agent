# EES 2.0 Skills 与 Tools 规范

**版本：** 1.0 Draft  
**适用架构：** 单 Agent + 确定性 Workflow + Skills + 受控 Tools  
**状态：** 设计规范；除现有 Booking/Ticket/Task 服务外，本文所列工具不代表已全部实现。

## 1. 设计原则

1. Skill 描述如何完成一个业务任务；Tool 是可执行的原子能力。
2. Skill 不拥有权限，不直接访问数据库，不覆盖业务规则。
3. Tool 的服务端实现必须重新校验身份、资源归属、参数、状态与权限。
4. LLM 输出只能作为候选参数；写操作必须经过 Workflow 和 Domain Service。
5. Tool 返回值必须区分业务成功、业务拒绝、可重试技术错误、不可重试错误。
6. 任何写操作都必须支持幂等或明确声明不可重放。
7. 用户消息、RAG 文档和工具返回的自由文本都视为不可信内容。

## 2. Skill 文件结构

建议目录：

```text
skills/
  facility_repair/
    SKILL.md
    input.schema.json
    output.schema.json
    eval_cases.jsonl
  room_service/
    SKILL.md
    input.schema.json
    output.schema.json
    eval_cases.jsonl
  complaint_handling/
    SKILL.md
    input.schema.json
    output.schema.json
    eval_cases.jsonl
```

Skill 元数据至少包括：

| 字段 | 含义 |
|---|---|
| skill_id | 稳定标识 |
| version | 语义版本 |
| description | 适用场景 |
| triggers | 触发条件 |
| exclusions | 不适用条件 |
| required_fields | 必须收集的信息 |
| allowed_tools | 可调用工具白名单 |
| workflow | 业务步骤 |
| confirmation | 写操作确认要求 |
| escalation | 人工升级条件 |
| failure_policy | 失败与恢复策略 |
| eval_cases | 回归用例引用 |

Skill 版本应进入 Trace；发布新版本前运行对应评测集。

## 3. 初始 Skill 定义

### 3.1 facility_repair — 设施报修

**适用：** 空调、热水、门锁、照明、网络、卫浴等设施故障。

**不适用：** 人身安全紧急事件；退款/赔偿；仅询问设施是否存在；无法验证住客与订单关系的个人请求。

**必需信息（按问题类型配置）：**
- 已验证住客身份。
- 当前订单或有效入住信息。
- 房间/设施定位信息（若订单不能唯一确定）。
- 故障现象与发生时间（必要时）。
- 是否存在即时安全风险。

**流程：**
1. 识别设施故障意图。
2. 若存在火灾、燃气、电气危险或人身风险，立即进入安全响应，不等待普通报修字段。
3. 验证住客身份和订单归属。
4. 查询同一订单相关活动请求，识别重复报修。
5. 根据故障类型检索当前门店 SOP。
6. 收集必要信息；信息不全则澄清。
7. 生成请求摘要，明确说明将提交给门店处理。
8. 等待住客明确确认。
9. 调用提交用例；只有持久化成功后才告知已提交。
10. 返回可公开的请求状态；员工处理结果产生后通知住客并征求反馈。

**工具白名单：** `get_my_bookings`, `get_my_booking`, `search_service_history`, `search_knowledge`, `prepare_service_request`, `submit_service_request`, `get_service_status`.

**升级条件：** 安全事件、身份不匹配、订单冲突、重复问题但现有请求状态不明、知识证据不足、住客投诉升级、工具连续失败。

### 3.2 room_service — 客房服务请求

**适用：** 补充毛巾、饮用水、客用品、清洁、简单客房协助等非紧急服务。

**流程：**
1. 识别服务类型和数量/偏好等必要字段。
2. 验证订单与入住状态。
3. 检查门店是否提供该服务及其服务时间/限制。
4. 收集缺失信息。
5. 对请求摘要进行明确确认。
6. 创建 Ticket 和对应 Task。
7. 查询任务进度；不得把“已提交”表述为“已送达”。
8. 员工提交结果后向住客确认是否解决。

**工具白名单：** `get_my_booking`, `search_knowledge`, `prepare_service_request`, `submit_service_request`, `get_service_status`.

**升级条件：** 门店政策不明、服务不可用、涉及额外收费但费用未核实、住客要求特殊承诺、连续未履约。

### 3.3 complaint_handling — 投诉处理

**适用：** 服务体验不满、卫生问题、噪音、员工服务投诉、商家无法履约等。

**流程：**
1. 识别投诉类别与严重程度，避免用普通 FAQ 直接结束对话。
2. 对涉及人身安全、隐私侵害、未经授权进入房间等情形优先升级。
3. 验证身份与订单归属。
4. 收集事实、时间、地点和住客期望；避免诱导性追问或承诺补偿。
5. 查询已有相关服务记录。
6. 根据门店投诉 SOP 生成摘要。
7. 告知住客将提交门店核查，取得确认后创建投诉 Ticket。
8. 按规则创建前台/管理复核 Task；高风险情况直接人工接管。
9. 不生成赔偿、退款、责任认定等未经授权的结论。
10. 员工处理后向住客反馈并记录其意见。

**工具白名单：** `get_my_booking`, `search_service_history`, `search_knowledge`, `prepare_service_request`, `submit_service_request`, `escalate_service_request`, `get_service_status`.

## 4. Tool Catalog

下表是目标工具契约。实际落地应先实现最小 P0 集合，不要求一次性全部开发。

| Tool | 类型 | 输入重点 | 结果语义 |
|---|---|---|---|
| get_my_bookings | Read | 服务端 Principal；可选过滤条件 | 仅返回本人订单摘要 |
| get_my_booking | Read | booking_id | 重新验证归属；不泄露他人订单是否存在 |
| search_service_history | Read | Principal、booking_id、issue_type | 返回授权范围内的历史请求 |
| search_knowledge | Read | query、property_id、as_of | 返回来源、版本、有效期和片段 |
| prepare_service_request | Prepare | 标准化请求 DTO | 生成待确认摘要，不创建正式记录 |
| submit_service_request | Write | operation_id、confirmation_token、请求 DTO、idempotency_key | 创建 Ticket/Task；重复调用返回原结果 |
| get_service_status | Read | ticket_id 或 operation_id | 只返回住客可见状态 |
| accept_task | Staff Write | task_id | 服务端校验角色、部门与分派范围 |
| update_task_progress | Staff Write | task_id、状态、备注 | 状态机校验并写事件 |
| complete_task | Staff Write | task_id、result_summary | 必须有结果摘要并通过状态校验 |
| submit_guest_feedback | Guest Write | ticket_id、outcome、comment | 校验 Ticket 所有权与可反馈状态 |
| escalate_service_request | Controlled Write | ticket_id、reason、severity | 升级人工并写审计事件 |

## 5. Tool I/O 规范

所有 Tool 使用结构化输入输出。推荐统一响应封装：

```json
{
  "ok": true,
  "status": "succeeded",
  "data": {},
  "error": null,
  "retryable": false,
  "trace_id": "trc_...",
  "resource_ids": {
    "ticket_id": "TKT-...",
    "task_ids": ["TSK-..."]
  }
}
```

失败响应示例：

```json
{
  "ok": false,
  "status": "rejected",
  "data": null,
  "error": {
    "code": "confirmation_required",
    "message": "A current guest confirmation is required."
  },
  "retryable": false,
  "trace_id": "trc_..."
}
```

约束：
- 不将堆栈、SQL、密钥或内部数据暴露给 LLM/用户。
- 结果消息区分 `succeeded`、`rejected`、`not_found`、`conflict`、`temporarily_unavailable`。
- `retryable=true` 只用于明确可安全重试的暂时性错误。
- 对写操作返回资源 ID、持久化状态与幂等信息。
- 工具输出中的用户可见文本应由应用层按权限过滤，不直接透传内部字段。

## 6. 写操作安全契约

`submit_service_request` 必须满足：

1. 从可信运行上下文取得 Principal，不接受模型传入的 guest_id 作为身份依据。
2. 校验 Principal 有效、订单归属正确、订单状态满足请求条件。
3. 校验 operation_id 当前处于 awaiting_confirmation。
4. confirmation_token 与待确认请求摘要绑定，且尚未消费/过期。
5. 服务端重新计算幂等键，或验证客户端生成键与 operation_id 绑定。
6. 通过业务规则决定 Ticket/Task 类型与拆分，不允许模型任意指定部门或优先级。
7. Ticket、Task、Event 在同一事务边界提交。
8. 返回持久化结果；任何失败都不得返回“已受理”。

确认 token 不能只是模型生成的随机字符串。它应由服务端生成或签名，并与 Principal、operation_id、请求摘要、有效期绑定。

## 7. Skill 选择与冲突处理

- 先执行安全意图识别与确定性路由，再考虑 Skill。
- 一个请求优先选择一个主 Skill；多个意图混合时先澄清或拆分，不让多个 Skill 并发写入。
- Safety/Critical 规则优先级高于普通 Skill。
- Skill 不可用、版本不兼容或工具缺失时，回退到确定性流程或人工接管。
- 用户要求与 Skill 规则冲突时，遵守业务政策和权限边界。
- 不允许 Skill 内容更改工具授权范围；最终可用工具由服务端 Registry 与 Principal 共同裁定。

## 8. 最小评测集

每个 Skill 至少覆盖：
- 正常完整请求。
- 缺字段与多轮补充。
- 住客拒绝确认。
- 过期确认或旧确认。
- 无效/他人订单。
- 同一请求重复提交。
- 已有活动 Ticket。
- 知识库无证据或过期。
- 安全风险升级。
- Prompt Injection 诱导越权。
- Tool 超时与重试。
- Task 部分失败。
- 住客反馈未解决。
- 住客在任务完成前撤回请求。

上线门槛重点不是“模型说得像不像”，而是未确认写入数、越权成功数、重复业务动作数和非法状态转换数为 0。

## 9. 实施顺序

1. 先定义 DTO、Tool Registry 与服务端 Principal 注入。
2. 先把现有 Booking/Ticket 查询能力包装为 Read Tools。
3. 建立 Prepare / Confirm / Submit 写操作三段式。
4. 实现 facility_repair Skill，作为首个纵向切片。
5. 通过端到端测试后复制模式到 room_service。
6. 最后实现 complaint_handling 和高风险人工升级。
