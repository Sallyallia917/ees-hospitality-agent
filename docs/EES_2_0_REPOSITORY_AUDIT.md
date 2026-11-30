# EES 2.0 Repository Baseline Audit

**审查日期：** 2026-11-29  
**审查对象：** `main`、`feat/mvp-2-0-ticket-domain`  
**审查方式：** GitHub 分支比较与关键文件静态审查  
**审查边界：** 本报告不代表已在本地执行 pytest、启动 Streamlit 或完成浏览器验收。

## 1. 分支结论

- 默认分支：`main`
- 候选基线：`feat/mvp-2-0-ticket-domain`
- 比较结果：候选分支领先 `main` 57 commits，落后 0 commits。
- GitHub 比较结果列出的文件差异集中于 9 个文件：`app.py`、`services/conversation_orchestrator.py`、`services/intent_router.py`、`services/semantic_classifier.py`、`services/ticket_service.py` 及相关测试。
- 两分支 README 内容相同，仍标注 MVP 1.9。
- 候选分支已具备 Ticket 领域增强，但尚未达到本项目定义的完整 EES 2.0。

**决策：暂不合并候选分支到 main。** 将其作为现有实现基线；在独立文档/开发分支完成架构基线与增量实现，待测试和演示验收后再通过 PR 合并。

## 2. 已核验的现有能力

### 2.1 Ticket 持久化与约束

审查文件：`services/ticket_service.py`、`tests/test_mvp_2_0_ticket_domain.py`

- SQLite 持久化 Ticket。
- 支持对旧表增加 `metadata_json`、`operation_id`、`issue_type` 字段，并回填 issue_type。
- 创建时支持 idempotency key。
- 对存在 booking_id 的活跃工单，使用 booking_id + issue_type 唯一索引避免重复活跃工单。
- 使用事务写入；数据库异常时回滚。
- 支持状态转换校验和历史记录。
- 支持同一订单不同 issue_type 并行创建。
- 测试覆盖并发重复创建、历史数据迁移、重复工单、状态终态等场景。

### 2.2 对话式服务工单

审查文件：`services/conversation_orchestrator.py`、`tests/test_mvp_1_9_service_ticket_workflows.py`

- 住客通过对话表达服务诉求。
- 对订单关联进行身份校验和重新读取。
- 维修、投诉、发票等场景收集必要信息后要求明确确认。
- 对话确认后调用 TicketService 创建本地演示工单。
- 支持工单状态查询及部分安全事件优先处理。
- 代码和 README 明确声明不连接真实 PMS/OTA/CRM/消息或派单系统。

### 2.3 当前员工处理入口

审查文件：`app.py`

- 存在员工演示工作台，可查看工单并更新 Ticket 状态。
- 工作台通过环境变量配置的演示 PIN 开启。
- 当前 README/界面已明确这不是生产级 RBAC。
- 当前员工工作台操作对象仍是 Ticket，而不是独立 Task。

## 3. 已识别的架构缺口

| 编号 | 缺口 | 当前证据 | EES 2.0 处理 |
|---|---|---|---|
| G-01 | 缺少 Task 领域实体 | 当前核心表为 tickets；未发现独立 Task 模型/服务 | 新增 Task、TaskEvent 与 TaskService |
| G-02 | Ticket 与执行任务耦合 | 员工工作台直接更新 Ticket 状态 | Ticket 表达住客诉求；Task 表达部门执行工作 |
| G-03 | 权限未形成服务层策略 | `staff=True`、演示 PIN 是调用/界面层标记 | 新增 Principal/Role/Permission Policy，在 Application/Service 层授权 |
| G-04 | 审计数据结构不足 | 主要以 `history_json` 保存状态历史 | 新增 append-only TicketEvent/TaskEvent |
| G-05 | 服务结果反馈闭环不完整 | 状态更新与住客确认解决尚未形成清晰分离 | 增加处理结果、住客反馈、重新打开/关闭规则 |
| G-06 | 外部系统边界未抽象 | 当前使用合成订单和本地 SQLite | 定义 Booking/PMS 与 Notification Adapter 接口，先用 Mock |
| G-07 | 版本与文档未同步 | 候选分支 README 仍为 MVP 1.9 | 2.0 PRD、架构、数据模型、验收报告统一版本 |

## 4. 重要设计约束

1. 不推倒现有 MVP 1.9 的对话路由、RAG、订单只读查询和 TicketService。
2. 先用增量迁移方式引入 Task 和事件表，不重写现有 Ticket 主键与历史。
3. 不将 LLM 作为权限判断器、状态机或交易执行器。
4. 住客明确确认只授权创建服务请求，不代表服务已完成。
5. Task 完成不自动等于 Ticket 解决；Ticket 解决也不自动等于住客满意。
6. 真实 PMS、OTA、微信通知和现场派单均不在当前版本实现范围；使用 Mock Adapter 演示接口契约。
7. 不将合成测试结果描述为真实酒店业务效果。

## 5. 验证限制与下一步

本次通过 GitHub 读取分支比较、README、核心服务、测试和 Streamlit 入口完成静态审查。当前未执行远端代码，不据此声称测试通过。

下一步：
1. 建立 Ticket / Task / Event 数据模型。
2. 定义 Ticket 与 Task 的状态机和一致性规则。
3. 将员工工作台改为基于 Task 的工作流。
4. 增加服务层 RBAC 与审计。
5. 执行全量 pytest、已有 RAG/路由评估及新增集成测试。
6. 完成浏览器端端到端验收后再提交合并 PR。
