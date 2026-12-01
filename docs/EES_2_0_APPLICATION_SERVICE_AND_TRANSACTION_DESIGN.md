# EES 2.0 Application Service 与事务一致性设计

**版本：** 1.0 Draft  
**基线分支：** `docs/ees-2-0-architecture-baseline`  
**状态：** 设计稿；尚未代表实现完成。  
**关联文档：** `EES_2_0_AGENT_ARCHITECTURE.md`、`EES_2_0_DOMAIN_MODEL.md`、`EES_2_0_SKILLS_TOOLS_SPEC.md`、`EES_2_0_HARNESS_WORKFLOW_DESIGN.md`

---

## 1. 目标与关键决策

本设计解决一个核心一致性问题：

> 住客明确确认服务请求后，系统需要创建 Ticket、一个或多个 Task，并记录相应事件。任何失败都不能留下业务含义不清晰的部分成功状态。

### 1.1 关键决策

1. 新增轻量 Application Service / Use Case 层，作为对话编排与领域服务之间的业务用例入口。
2. P0 采用共享 SQLite Connection 的 Unit of Work；Ticket、Task 和相关 Event 在一个本地数据库事务中提交或回滚。
3. TicketService / TaskService 保留领域规则，但逐步将“自行创建连接并提交事务”的模式改为支持注入 Unit of Work Connection。
4. ConversationOrchestrator 不再负责拼接 Ticket 与 Task 的持久化步骤；只负责对话状态、澄清和确认流程，确认后调用 Application Service。
5. 住客确认必须绑定服务端待确认 operation；不接受任意自然语言“好的”作为跨请求通用写授权。
6. 写操作必须幂等；超时后先查询原 operation 结果，禁止盲目重复创建。
7. 外部通知不在数据库事务内执行；P0 只记录本地结果，后续用 Outbox 可靠发送。
8. 不引入微服务、消息队列或分布式事务。

## 2. 当前代码基线审查

以下结论基于本分支当前可读取的实现。

### 2.1 TicketService

- `TicketService` 自行管理连接；文件数据库每次通过 `_connect()` 创建连接，`_connection(write=True)` 执行 `BEGIN IMMEDIATE` 并自行 commit/rollback。
- `tickets` 表已有唯一 `idempotency_key`、`operation_id`、`issue_type`，并有基于 `booking_id + issue_type` 的活跃 Ticket 部分唯一索引。
- Ticket 状态机与部分 Task 取消联动逻辑位于 TicketService。
- Ticket 历史目前通过 `history_json` 保存；当前并没有可据此宣称已经实现统一 TicketEvent 表。

### 2.2 TaskService

- `TaskService` 同样自行创建连接并管理事务。
- `tasks` 表通过外键关联 `tickets`；Task 创建时会检查父 Ticket 存在且未处于关闭/取消/解决状态。
- Task 有唯一 `idempotency_key`；Task 状态事件写入 `task_events`，并以数据库触发器限制 UPDATE/DELETE。
- Task 状态更新与对应 TaskEvent 在 TaskService 自身事务内完成。
- TaskService 初始化依赖 TicketService 已先创建 `tickets` 表。

### 2.3 ConversationOrchestrator

- `ConversationOrchestrator` 直接持有 BookingService 与 TicketService。
- 当前构造函数在未注入 TicketService 时默认创建 `TicketService(':memory:')`。
- 服务请求对话逻辑位于 Orchestrator 内；当前 TaskService 并未作为同一应用用例的一部分完成 Ticket + Task 原子编排。
- `:memory:` 数据库是连接/实例级资源。TicketService 和 TaskService 分别使用独立的内存连接时，不会自动共享同一份数据库状态。

### 2.4 当前风险

如果应用层简单执行：

```python
ticket = ticket_service.create_ticket(...)
task = task_service.create_task(ticket_id=ticket["ticket"]["ticket_id"], ...)
```

两个 Service 各自提交事务，无法保证两步原子性。若 Ticket 已提交而 Task 创建失败，系统会留下“Ticket 已存在但没有执行任务”的部分成功状态。

因此，本设计不建议只在 Orchestrator 中增加一次 TaskService 调用；必须先统一事务边界。

## 3. 目标调用关系

```mermaid
sequenceDiagram
    participant Guest as Guest Chat
    participant Orch as ConversationOrchestrator
    participant App as SubmitServiceRequest
    participant UoW as UnitOfWork
    participant Policy as RequestPolicy
    participant Ticket as Ticket Domain
    participant Task as Task Domain
    participant DB as SQLite
    Guest->>Orch: 明确确认待提交摘要
    Orch->>App: principal + operation_id + confirmation
    App->>Policy: 校验身份/归属/状态/拆单规则
    App->>UoW: begin transaction
    UoW->>Ticket: create ticket (same connection)
    Ticket->>DB: INSERT ticket
    loop 每个执行任务
        UoW->>Task: create task (same connection)
        Task->>DB: INSERT task + task_event
    end
    App->>DB: persist operation result / domain events
    App->>UoW: commit
    UoW-->>App: committed result
    App-->>Orch: ticket_id + task_ids + status
    Orch-->>Guest: 已成功受理（基于持久化结果）
```

调用规则：
- Orchestrator 只提交已确认的标准化请求。
- Application Service 是唯一负责跨 Ticket/Task 协调的入口。
- Domain Service 负责各自领域不变量；不能由 Application Service 绕过。
- Repository 只负责持久化，不承载自然语言判断。
- LLM 不直接调用 Repository，也不生成可信 Principal。

## 4. 建议代码结构

第一阶段采用最小增量，不要求一次性搬迁全部现有模块：

```text
services/
  application/
    __init__.py
    submit_service_request.py
    service_request_policy.py
    request_confirmation.py
    results.py
  persistence/
    __init__.py
    database.py
    unit_of_work.py
  ticket_service.py
  task_service.py
  conversation_orchestrator.py
```

后续再按需要拆分：
- `feedback_service.py`
- `task_workflow_service.py`
- `outbox_service.py`

避免为了符合理想目录结构而大规模移动现有代码。

## 5. 核心对象与接口

### 5.1 Principal

Principal 必须来自可信登录/会话认证层，不得从 LLM 参数中获取。

```python
@dataclass(frozen=True)
class Principal:
    subject_id: str
    subject_type: str       # GUEST / STAFF / SYSTEM
    roles: tuple[str, ...]
    property_ids: tuple[str, ...]
```

当前 EES 演示身份只可用于演示，不应包装成生产级认证。生产部署需要可信身份提供方、会话签名、过期策略和服务端授权。

### 5.2 标准化请求 DTO

```python
@dataclass(frozen=True)
class ServiceTaskSpec:
    task_type: str
    department: str
    title: str
    description: str
    priority: str = "NORMAL"

@dataclass(frozen=True)
class ServiceRequestCommand:
    operation_id: str
    confirmation_token: str
    booking_id: str
    category: str
    issue_type: str
    description: str
    priority: str
    tasks: tuple[ServiceTaskSpec, ...]
```

重要约束：
- `guest_id` 从 Principal 推导，不由模型提供。
- `department`、`task_type`、`priority` 应由服务端策略映射或校验；不能信任 LLM 自行决定的部门分派。
- `tasks` 是经 RequestPolicy 验证后的任务计划，不是直接接受模型任意拆单。
- 订单归属由 BookingService 使用 Principal 重新验证。

### 5.3 Application Service

```python
class SubmitServiceRequest:
    def __init__(self, uow_factory, booking_service, confirmation_service,
                 request_policy, clock):
        ...

    def execute(self, principal, command):
        # 1. Validate Principal and current confirmation.
        # 2. Verify booking ownership and eligibility.
        # 3. Normalize and validate request/task plan.
        # 4. Resolve operation idempotency.
        # 5. Open one Unit of Work.
        # 6. Create Ticket, Tasks, Events on the same connection.
        # 7. Persist operation outcome.
        # 8. Commit and return persisted identifiers.
        ...
```

Use Case 返回值至少包括：
- `ok`
- `created`（是否本次新建）
- `ticket_id`
- `task_ids`
- `ticket_status`
- `operation_id`
- `deduplicated_by`（如适用）
- `error_code`（失败时）

不能在事务提交前向调用方返回“已受理”。

## 6. Unit of Work 设计

### 6.1 为什么采用共享 Connection

SQLite 的事务属于 Connection。两个 Service 分别打开连接并各自 commit，不会因为它们使用同一个 db_path 就自动成为同一个事务。

因此 UoW 应持有唯一 Connection，并将它注入 Ticket/Task Repository 或支持 Connection 参数的领域服务。

### 6.2 接口草案

```python
class SQLiteUnitOfWork:
    def __init__(self, connection_factory):
        self.connection_factory = connection_factory
        self.conn = None

    def __enter__(self):
        self.conn = self.connection_factory()
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("BEGIN IMMEDIATE")
        return self

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is not None:
                self.conn.rollback()
            elif self.conn.in_transaction:
                self.conn.commit()
        finally:
            self.conn.close()
```

此代码仅为接口示意，实际实现要处理：
- 已 commit/rollback 后的重复调用。
- 连接工厂和内存数据库生命周期。
- 初始化迁移不能在业务事务中意外运行。
- SQLite busy timeout 与并发写冲突。
- 异常映射与日志脱敏。

### 6.3 推荐改造方式

**优先方案：Repository 接受 Connection。**

- 抽出 `TicketRepository(conn)` 与 `TaskRepository(conn)`，只实现 SQL 持久化。
- TicketService / TaskService 保留业务校验与状态机，但可由 Use Case 传入同一个 Repository/UoW。
- 旧公开 Service 方法可保留兼容包装：未传 UoW 时自行创建事务；传入 UoW 时不自行 commit。
- 不允许嵌套 Service 在外层事务内另开连接并提交。

这样比直接把所有方法改为可选 `conn` 并散落条件 commit 更容易测试。

**备选方案：Connection 注入现有 Service。**

改动更少，但需要严格约定：由外部传入 Connection 时 Service 不拥有事务，不 commit、不 rollback、不关闭连接。应避免该规则在多个方法中重复实现而造成维护负担。

### 6.4 内存数据库测试

测试中不能为 TicketService 与 TaskService 各创建一个独立的 `:memory:` 实例，然后期待它们共享表数据。

推荐：
- UoW 每次测试持有一个共享连接；或
- 使用 SQLite URI shared-cache，并确保连接生命周期受控；或
- 使用临时文件数据库做并发与恢复测试。

并发、锁冲突和迁移测试优先使用临时文件数据库，更接近真实文件数据库行为。

## 7. 提交服务请求的事务步骤

在同一事务中：

1. 查询 operation 是否已有持久化结果。
2. 若已完成且请求摘要一致，返回原 Ticket/Task 结果。
3. 若 operation_id 相同但请求摘要不同，返回 `idempotency_conflict`。
4. 创建 Ticket。
5. 根据服务端 RequestPolicy 生成 Task 计划并创建 1..N Task。
6. 每个 Task 创建时写入初始 TaskEvent。
7. 写入 Ticket 领域事件（若当前 TicketEvent 表尚未实现，P0 可先在同一事务中追加兼容审计记录，并在独立迁移中引入正式事件表；不能伪称已有统一事件表）。
8. 保存 operation 执行结果，供超时恢复查询。
9. 提交事务。

任意步骤抛出异常时，整个事务 rollback。

### 7.1 TicketEvent 的决策

当前 Ticket 主要通过 `history_json` 保存历史，Task 已有 append-only `task_events`。

P0 不应在本次事务重构中同时大规模改造所有历史结构。推荐分两步：
- 第一步：保证 Ticket/Task/TaskEvent 在同一事务中创建；Ticket 历史仍按现有机制更新。
- 第二步：增加正式 `ticket_events` 表及追加写入接口，逐步将 `history_json` 定位为兼容历史/展示缓存。

无论采用哪一步，Ticket 写入与其审计记录必须处于同一事务。

## 8. 幂等策略

必须区分三个标识：

| 标识 | 作用 | 生命周期 |
|---|---|---|
| conversation_id | 对话会话 | 多轮对话 |
| operation_id | 一次明确的业务请求/确认 | 从准备请求到最终完成 |
| idempotency_key | 一次持久化写操作的重放保护 | 跨重试保持稳定 |

建议规则：
- Ticket key：由服务端基于 `operation_id + "ticket"` 生成稳定键。
- Task key：由服务端基于 `operation_id + task_type + department + stable_task_slot` 生成稳定键。
- 请求摘要：对规范化业务字段生成 hash；同 operation_id 的请求摘要变化则拒绝重放。
- 数据库唯一约束是最终并发防线；应用层先查询只是优化，不替代唯一约束。
- 捕获唯一约束冲突后，读取原资源并比较请求摘要，只有语义相同才返回原结果。

不建议仅用描述文本 hash 作为唯一键，因为同一住客可能合法地重复提出相似问题；业务请求必须由 operation_id 界定。

## 9. 确认机制

用户明确确认必须关联当前待提交请求，建议存储：

- operation_id
- principal_subject_id
- booking_id
- canonical_request_hash
- confirmation_status
- created_at / expires_at
- consumed_at

确认流程：
1. Prepare 阶段生成待确认摘要与服务端 operation_id。
2. 用户看到摘要、范围和必要说明。
3. 用户明确确认后，服务端将 confirmation 状态标记为可消费。
4. Submit Use Case 校验 Principal、operation_id、请求 hash、有效期和未消费状态。
5. 事务提交后记录确认已消费及业务资源关联。
6. 同一确认重放返回原结果；过期、错配或已绑定其他请求的 token 拒绝。

如果确认状态与业务记录位于同一数据库，应与业务提交放在同一事务中。若确认由会话存储管理，则必须通过 operation 状态和幂等查询处理跨存储不一致。

## 10. 失败场景与恢复策略

| 失败场景 | 预期行为 | 是否重试 |
|---|---|---|
| Principal 无效 | 拒绝，不创建任何记录 | 否 |
| Booking 不属于当前住客 | 拒绝，不泄露他人订单信息 | 否 |
| 确认缺失/过期 | 返回需重新确认 | 否 |
| Ticket 插入失败 | 整体回滚 | 通常否 |
| 第二个 Task 插入失败 | Ticket 和所有 Task 一并回滚 | 修复原因后由用户重试 |
| TaskEvent 插入失败 | Task 与 Ticket 一并回滚 | 受控重试 |
| 唯一键冲突 | 查询并返回原 operation 结果或冲突 | 不盲目重放 |
| 提交后响应超时 | 按 operation_id 查询已提交结果 | 查询，不重建 |
| 通知服务失败 | 本地业务事务保持成功，通知进入 Outbox 待发送 | 可按 Outbox 策略重试 |
| SQLite busy/锁冲突 | 返回暂时不可用；保持幂等键 | 有界重试 |

关键区分：**数据库事务提交前的异常应整体回滚；提交后响应丢失是“结果未知”，必须查询结果，不能假定失败。**

## 11. Outbox：P1，不阻塞 P0

当 Ticket/Task 创建成功后需要发送通知时，不应在数据库事务中同步调用微信、短信或外部 PMS。

未来可新增：

```sql
CREATE TABLE outbox_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
```

业务事务中写入 Outbox；独立 Dispatcher 发送并更新状态。发送端需支持 event_id 幂等。当前项目没有真实通知集成，P0 只定义接口和测试替身，不宣称已具备可靠外部通知。

## 12. 从现有代码迁移的实施步骤

### Step 1 — 固定当前行为
- 记录 TicketService / TaskService 当前公开 API 与返回结构。
- 备份演示 SQLite 数据。
- 为现有 Ticket 去重、状态机、Task 幂等与事件写入建立回归测试。
- 确认测试使用同一 db_path 或共享 UoW，而非两个独立 `:memory:` 数据库。

### Step 2 — 抽取持久化边界
- 建立统一 Database/ConnectionFactory。
- 实现 SQLiteUnitOfWork。
- 将 Ticket/Task SQL 操作逐步移入 Repository。
- 确保 UoW 传入时 Repository 不自行 commit。

### Step 3 — 实现 SubmitServiceRequest
- 新增 Request DTO、ConfirmationService、RequestPolicy。
- 先支持一个 Skill 场景：设施报修。
- 服务端依据 issue_type 生成确定性的初始 Task 计划。
- 在一个事务中创建 Ticket + Task + TaskEvent。

### Step 4 — 接入 ConversationOrchestrator
- 保留现有意图路由、订单验证、澄清与确认对话。
- 删除/委托 Orchestrator 中直接写 Ticket 的路径。
- 用户确认后调用 SubmitServiceRequest。
- 根据 Use Case 返回值生成住客答复。
- 兼容旧调用与既有测试，避免一次性重写对话流程。

### Step 5 — 端到端验证
- 住客报修成功创建 Ticket + Task。
- 重复确认返回同一资源。
- 任一 Task 创建失败，Ticket/Task/Event 全部回滚。
- 提交后模拟响应超时，恢复查询返回原结果。
- 未确认、身份不符、订单不符、请求冲突全部拒绝。

## 13. 测试矩阵与验收门槛

### 13.1 单元测试
- DTO 字段校验与规范化。
- Principal 缺失/类型错误。
- Confirmation token 过期、错配、已消费。
- RequestPolicy 对不同 issue_type 的 Task 拆分。
- 同 operation_id 不同 request hash 冲突。

### 13.2 事务集成测试
- Ticket + 单 Task + TaskEvent 一次提交。
- Ticket + 多 Task + 多 TaskEvent 一次提交。
- Ticket 创建后第二个 Task 故意抛异常，验证全部回滚。
- TaskEvent 插入失败，验证 Task 与 Ticket 回滚。
- commit 后模拟调用方超时，查询返回原资源。
- 同一 operation 并发提交，最终仅有一组 Ticket/Task。
- 文件数据库外键约束开启。
- 迁移前已有 Ticket 数据完整保留。

### 13.3 业务回归
- 未确认请求正式 Ticket 创建数为 0。
- 同一 booking_id + issue_type 的活跃 Ticket 去重规则保持。
- 不同 issue_type 可按现有规则并行。
- 已关闭 Ticket 的历史 operation 重放不会创建新 Task。
- Task 完成不自动关闭 Ticket。
- 现有 Ticket 取消规则不被事务重构破坏。
- 原有 RAG、路由、订单查询和 Ticket 测试不退化。

### 13.4 P0 验收门槛

- 所有写路径通过 Application Service。
- Ticket + Task + TaskEvent 共用同一 SQLite 事务。
- 事务失败时新增业务记录全部回滚。
- 同一 operation 并发/重放不会产生重复资源。
- 结果未知时可查询恢复，不盲目重建。
- LLM 和 UI 均不能绕过服务端身份、确认、业务规则。
- 原有测试全部通过，并新增上述集成测试。
- README 明确当前演示身份、合成数据和无真实 PMS/通知集成。

## 14. 尚需业务确认的事项

以下规则在实现前必须明确，不能由开发或模型自行决定：

1. 设施报修是否始终创建一个 REPAIR Task，哪些情况需要额外 FRONT_DESK_REVIEW？
2. 一个请求涉及多个故障时，是一个 Ticket 多 Task，还是多个 Ticket？拆分规则应基于业务归属与住客目标，而非简单按关键词拆分。
3. Task 全部完成后，哪些问题可进入 PENDING_USER，哪些需要员工复核？
4. 住客撤回时，如果 Task 已 ACCEPTED / IN_PROGRESS，由谁决定取消、继续或补偿？
5. 同一 booking_id + issue_type 的活跃 Ticket 已存在时，新请求应追加到旧 Ticket、提示查看进度，还是在确认后允许另建？当前数据库唯一索引会阻止第二个活跃 Ticket。

## 15. 推荐的第一个开发切片

不要一次实现所有 Skill、Feedback、Outbox 和员工 RBAC。

第一个切片只做：

**设施报修确认 → SubmitServiceRequest → 同事务创建 Ticket + 1 个 REPAIR Task + TaskEvent → 返回持久化结果。**

完成后再增加多 Task 拆分、员工处理、住客反馈。

这是风险最可控、最容易写自动化测试、也最能证明 EES 从“对话式客服”演进为“业务流程 Agent”的工程切片。
