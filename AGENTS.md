# QPanel 开发约束 (AGENTS.md)

## 1. 文档体系与 Spec-First 需求锁定约束

- **文档分工与定位**：
  - [`docs/CORE-PRD.md`](docs/CORE-PRD.md)：平台核心产品需求规范（用户需求锁定基线，记录产品功能范围、交互行为、业务规则、验收边界及已确认的实现方案约束）；
  - [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)：全局架构规范、分层边界、显式插件契约（`Ports & Adapters`）、依赖注入装配、数据库表结构与三容器部署规范；
  - [`docs/USER-GUIDE.md`](docs/USER-GUIDE.md)：面向最终用户与私有化部署运维人员的安装配置、看盘操作、通达信公式编写与 Webhook 对接指南；
  - [`README.md`](README.md)：仓库概览、功能特性、快速启动、安全机制与开发命令入口。
- **PRD 需求锁定与修改审批（硬性约束）**：
  - 修改 [`docs/CORE-PRD.md`](docs/CORE-PRD.md) 的任何内容必须先经过开发者（用户）明确确认，严禁私自修改或裁剪已锁定需求；
  - 新增需求或变更既有行为时，必须先读取并更新相关 `docs/` 文档（覆盖 `CORE-PRD.md`、`ARCHITECTURE.md`、`USER-GUIDE.md`），确认跨文档规则一致后，方可修改 `backend/`、`frontend/` 与测试代码；
  - 严禁未经文档定义擅自增减界面核心控件、预设设置项、复权逻辑或数据库持久化语义。
- **终态客观陈述**：`docs/` 下所有文档必须直接陈述系统当前设计与实现，严禁写入历史版本对比或演进过渡性措辞（历史变更过程仅保留在 Git 提交记录中）。
- **用户文档同步**：涉及面向用户的产品功能、交互入口、环境变量、指标算子或部署方式变化时，须同步更新 [`README.md`](README.md) 与 [`docs/USER-GUIDE.md`](docs/USER-GUIDE.md)。

## 2. 模块边界、依赖装配与三容器约束

- **显式插件契约（`Ports & Adapters`）覆盖四个外部异构边界**：
  1. 行情数据源契约 `ports/market_data.py`（主源 `TdxEltdxAdapter`，低频辅助 `AkshareAuxAdapter`）；
  2. 公式算子与预判算法插件契约 `ports/formula_operator.py`（含 `MA`、`PMA`、`CROSS_ETA` 斜率预判等独立可替换插件）；
  3. 通知发送通道契约 `ports/notifier.py`（带 `SSRF` 私网拦截的通用 Webhook 引擎，内置飞书模板与签名）；
  4. 前端图表适配契约 `frontend/src/components/chart-adapter/StockChartPort.ts`。
- **依赖注入装配与模块数据隔离**：
  - 内部业务模块不编写空壳抽象基类与多层重复 DTO 拷贝；所有核心 `Service` 必须统一经由 `core/container.py` 依赖注入容器装配，禁止在业务函数内硬编码全局单例；需要扩展多实现时，基于 `typing.Protocol` 结构化子类型扩展；
  - `api/` 路由层严禁直接编写 SQLAlchemy 查询；各业务 `Service` 严守自身管辖表边界，跨模块状态联动统一通过公开 `Service` 方法或 `core/events.py` 异步领域事件总线完成。
- **三容器部署边界**：所有自研代码（前端静态构建产物 + 后端 API + 内嵌异步调度模块）统一构建于单一 `qpanel` 容器镜像中，默认 `compose.yaml` 仅包含 `qpanel`、`postgres`、`redis` 三个容器；仅无原生 Python SDK 的外部第三方守护进程允许独立成容器接入。

## 3. 防御性编程与安全约束

- **SSRF 私网阻断**：用户配置的通用 Webhook 请求必须经由 `SafeWebhookClient`，在发送前解析域名并拒绝回环地址、局域网/容器私网段及保留非公网 IP（含云元数据网段），禁用重定向并限制超时与响应体积。
- **金融数值与停牌/集合竞价边界**：数据库价格与分红使用精确 `Decimal / NUMERIC(18, 4)`；NumPy 向量计算开启 `errstate` 将除零与窗口不足捕获为 `NaN`，API 出口统一将 `NaN / ±Inf` 转换为 `null`；比较运算带 `1e-8` 容差；盘中 `volume == 0` 停牌股及 `09:25` 前未定盘集合竞价数据严禁拼入动态 K 线。
- **交易所时钟约束**：严禁直接调用本地无时区 `date.today()` 或 `datetime.now()`，所有市场交易日与盘中窗口判定必须经由绑定交易所时区的 `MarketClock` 执行。
- **公式安全沙箱**：麦语言编译器严禁使用 `eval / exec`，必须执行中间变量拓扑环检测、周期参数上限（`1..1000`）、麦语言 `AST` 节点数上限检查及最小预热窗口推导。

## 4. 交付与验证门禁

- 每次里程碑提交与最终交付前，必须真实执行并通过后端 `ruff check`、`pytest` 全量测试，以及前端 `tsc --noEmit` 类型检查与 `vite build` 生产构建，如实汇报真实测试结果。
