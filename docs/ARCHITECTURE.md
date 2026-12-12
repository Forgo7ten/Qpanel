# QPanel · 系统架构与模块契约规范 (ARCHITECTURE)

> **版本**：v1.0  
> **状态**：已定稿（Approved）  
> **关联文档**：[AGENTS.md](../AGENTS.md) · [CORE-PRD.md](CORE-PRD.md) · [USER-GUIDE.md](USER-GUIDE.md)

## 1. 部署拓扑与三容器架构

QPanel 采用单自研全栈应用容器（`qpanel`）配合标准存储容器（`postgres`、`redis`）的 3 容器 Docker Compose 部署结构：

```mermaid
flowchart TB
    Client["桌面与移动浏览器 (:8080)"] --> QPanel["qpanel 全栈应用容器 (Python 3.12)"]

    subgraph SingleProcess["qpanel 容器内部 (依赖注入容器 + 异步事件总线)"]
        API["FastAPI 路由与静态托管层: Vite SPA 静态产物 / HttpOnly Session 鉴权 / REST 与 SSE"]
        Services["业务服务层: AuthService / WatchlistService / SyncService / IndicatorService / AlertService / SchedulerModule"]
        Ports["四大插件契约层 (Ports & Adapters): MarketDataProvider / FormulaOperator / NotificationSender / StockChartPort"]
        API --> Services
        Services --> Ports
    end

    QPanel --> PG["postgres 容器 (PostgreSQL 16 Alpine)"]
    QPanel --> RD["redis 容器 (Redis 7 Alpine)"]
    Ports --> TDX["通达信行情节点集群 (TCP 7709)"]
    Ports --> WebhookTarget["外部 Webhook 端点 (飞书机器人 / 自定义服务)"]
```

- **进程与运行模式开关**：`qpanel` 默认以 `QPANEL_RUN_MODE=all` 在单个 Asyncio 进程 Lifespan 内挂载 `SchedulerModule`（负责交易时段盘中快照轮询、`15:20` 收盘归档与 `20:00` 晚间复核、待发送通知重试及凌晨过期数据清理），进程内共享 `TdxClient` 连接池、数据库连接池与内存 `SSE` 广播器；同时支持通过环境变量拆分为独立的 `web` 与 `worker` 进程模式。
- **第三方网关接入边界**：具备原生 Python SDK 的数据源直接以内部 Adapter 模块集成；仅无原生 Python SDK 的外部第三方守护进程允许作为可选 Compose Service 独立部署并通过网络 Adapter 接入。

## 2. 目录分层与演进接缝规范

```text
qpanel/
├── compose.yaml                      # 3 容器编排定义 (qpanel + postgres + redis)
├── Dockerfile                        # 多阶段构建：Node 编译前端 dist -> Python 运行时镜像
├── .env.example                      # QPANEL_ 环境变量配置模板
├── AGENTS.md                         # Spec-First 需求锁定与工程开发约束
├── README.md                         # 仓库概览、功能说明与快速部署入口
├── assets/                           # SVG 品牌矢量图标资源
├── docs/                             # CORE-PRD.md / ARCHITECTURE.md / USER-GUIDE.md / guide/
├── frontend/                         # React + Vite + TypeScript 静态单页应用
│   └── src/
│       ├── api/                      # 类型化 API 客户端与 SSE 实时事件监听
│       ├── components/
│       │   ├── auth/                 # 登录与注册认证视图
│       │   ├── layout/               # 顶部单行导航栏、Ctrl+K 全局证券搜索弹窗
│       │   ├── watch-table/          # TanStack Table + @dnd-kit 动态列、紧凑双行单元格与展开参考开关
│       │   ├── stock-drawer/         # 右侧滑出个股当日分时（AVGP 均价线）、多周期 K 线与分红详情抽屉
│       │   ├── chart-adapter/        # StockChartPort 图表契约与 KlineChartsAdapter 实现
│       │   ├── formula-modal/        # [内置指标 | 自定义公式] 双标签与单股试算预览弹窗
│       │   ├── alerts/               # 三级作用域预警规则管理与批量操作面板
│       │   └── settings/             # 通用 Webhook (飞书预设/加签) 与系统管理面板
│       └── styles/                   # 深浅双主题、红绿涨跌色变量与 tabular-nums 等宽数字样式
└── backend/                          # Python 模块化后端
    ├── pyproject.toml
    ├── alembic.ini
    ├── alembic/                      # Alembic 数据库版本迁移脚本
    ├── src/qpanel/
    │   ├── core/                     # cache, clock, config, container, events, security
    │   ├── db/                       # session 与 12 组核心持久化实体 ORM 模型定义
    │   ├── domain/                   # 不可变领域值对象、枚举、价格小数位推断与领域事件
    │   ├── ports/                    # 显式 Protocol 接口契约 (market_data, formula_operator, notifier)
    │   ├── adapters/                 # 插件适配器实现 (providers 含 CanonicalMarketTranslator, formula, notifiers)
    │   ├── services/                 # 模块化业务服务 (auth, watchlist, sync, indicator, alert)
    │   ├── scheduler/                # 交易时段定时任务与通知重试调度器
    │   ├── api/                      # FastAPI 路由、Cookie/CSRF 鉴权与静态 SPA 托管
    │   └── main.py                   # 应用组装与 ASGI 入口
    └── tests/                        # 自动化单元与集成测试套件
```

### 2.1 分层契约与演进接缝

1. **四大异构插件契约（`Ports & Adapters`）**：
   - **行情数据源契约**（`ports/market_data.py`）：采用“原始行情源适配器（`RawMarketFeedPort`，主源 `TdxEltdxAdapter`、低频辅助 `AkshareAuxAdapter`）→ 通达信标准中间数据格式（`TdxCanonicalQuote` / `TdxCanonicalBar` / `TdxCanonicalCapitalChange` / `TdxCanonicalSecurity`，统一采用 `exchange + code`、价格单位元、成交量单位手、每 10 股税前现金分红与送配股量纲）→ 标准中间转换器（`CanonicalMarketTranslator` 实现 `MarketDataProvider`，统一执行 `Decimal` 精度量化、单只异常证券跳过保护与权息摘要哈希计算）→ 多市场路由器（`MarketDataRouter`）”两段式结构；扩展或替换上游行情 SDK 仅需实现 `RawMarketFeedPort`。
   - **公式算子与预判算法契约**（`ports/formula_operator.py`）：麦语言 `AST` 编译器（禁止 `eval / exec`，强制拓扑环检测、AST 节点数上限与 `1..1000` 周期参数校验）与向量化算子注册表（含 `MA`、`EMA`、`SMA`、`PMA` 下一周期预测均线、`CROSS_ETA` 线性回归斜率预计交汇周期等独立可替换插件）。
   - **通知发送通道契约**（`ports/notifier.py`）：由 `UniversalWebhookSender` 组合统一 `SSRF` 防护客户端（`SafeWebhookClient`，每次请求前解析目标域名并拦截回环地址、局域网/容器私网段及保留非公网 IP，禁用重定向、过滤危险请求头、限制 `5s` 超时与 `4096B` 响应读取，并对含凭据路径的请求执行异常与日志脱敏）与可插拔渠道注册表（`NotificationChannelPlugin` / `NotificationChannelRegistry`，内置飞书彩色交互卡片与纯文本 `HMAC-SHA256` 加签、`Telegram` Bot HTML、`PushPlus` Markdown、`Bark` `/push` JSON、通用 `Markdown` 与自定义 `JSON` 模板插件）。
   - **前端图表适配契约**（`frontend/src/components/chart-adapter/StockChartPort.ts`）：隔离业务抽屉与底层图表库，统一接收单日分时序列（含黄色均价线 `AVGP` 与昨收基准线）及预热后的多周期双复权 K 线、主副图指标序列。
2. **依赖注入装配（`core/container.py`）**：所有核心业务 `Service` 与基础设施客户端（缓存 `CacheBackend`、绑定交易所时区的 `MarketClock`、异步事件总线 `EventBus`、凭据加解密 `SecretVault`）统一由 `AppContainer` 实例化并注入路由与调度器，禁止在业务函数内硬编码全局单例，支持基于 `typing.Protocol` 结构化子类型横向扩展多实现。
3. **模块数据隔离与金融数值边界**：`api/` 路由层不直接编写 `SQLAlchemy` 查询；各业务 `Service` 仅维护自身管辖表，跨模块状态联动通过公开 `Service` 方法或 `EventBus` 完成。数据库价格采用 `Decimal / NUMERIC(18, 4)`，股票与 ETF 展示小数位根据最近未复权行情与资产基准动态推断为 `2~4` 位（普通 A 股 `2` 位、场内 ETF 如 `SH.513530` 自动 `3` 位）；NumPy 向量计算开启 `errstate` 将除零与窗口不足转为 `NaN`，比较运算带 `1e-8` 容差，API 出口统一将 `NaN / ±Inf` 转换为 `null`；交易日 `09:25` 前未定盘集合竞价数据与 `volume == 0` 停牌股快照不拼入动态 K 线。
4. **领域事件驱动**：盘中快照更新、正式收盘 K 线入库、除权除息 `qfq` 历史序列原子重刷与预警触发均向 `EventBus` 发布领域事件，驱动指标缓存失效与 `SSE` 实时事件流推送（采用同源 `HttpOnly Cookie` 鉴权，写操作校验跨站 `CSRF` 来源）。

## 3. 数据库持久化模型（12 组核心存储实体）

| 序号 | 表名 | 主键 / 唯一约束 | 职责说明 |
| :--- | :--- | :--- | :--- |
| 1 | `users` | PK `id`, UQ `username_lower`, UQ `email_lower` | 用户身份、`Argon2id` 密码哈希、角色（`ADMIN` / `USER`）、主题与涨跌色及默认复权偏好 `preferences_json` |
| 2 | `user_sessions` | PK `id`, UQ `token_hash` | 同源 `HttpOnly` 会话令牌哈希、滑动过期时间 `expires_at`、客户端标识 |
| 3 | `system_settings` | PK `key` | 全站注册模式（`OPEN` / `INVITE_ONLY` / `CLOSED`）、单用户资源配额、盘中轮询周期配置 |
| 4 | `invitation_codes` | PK `id`, UQ `code_hash` | 一次性注册邀请码哈希、创建人、使用人、吊销标记与过期时间 |
| 5 | `securities` | PK `id`, UQ `security_uid` | 证券主数据（`SH.600519`、名称、拼音首字母 `pinyin_abbr`、品种 `STOCK / ETF / INDEX`、`qfq_factor_hash`、`data_version`） |
| 6 | `kline_bars` | PK `(security_id, timeframe, adjust_mode, bar_date)` | 多周期（`1d` / `1w` / `1M`）双复权（`qfq` / `none`）K 线数据，开高低收价格为 `NUMERIC(18, 4)` |
| 7 | `dividend_events` | PK `id`, UQ `(security_id, ex_date)` | 除权除息日期与税前每股现金分红金额 |
| 8 | `trading_calendar` | PK `(market, cal_date)` | 市场开休市状态及数据来源优先级（`ADMIN_OVERRIDE` > `TDX_ACTUAL` > `AKSHARE_SYNC`） |
| 9 | `watch_groups` | PK `id`, UQ `(user_id, name)` | 用户自选分组标签、排序权重与 `use_custom_columns` 独立列视图开关 |
| 10 | `watch_items` | PK `id`, UQ `(user_id, security_id)` | 用户自选证券总池、全局排序、所属分组 ID 列表 `group_ids_json` 与组内排序 `group_orders_json` |
| 11 | `user_formulas`, `table_columns` | PK `id`, UQ `(user_id, name)`（公式） | 用户保存的麦语言公式定义，以及全局/分组动态列顺序与参数配置（初始默认内置列为 `股息率(TTM)`、`日线 MA5`、`日线 MA60`、`日线 MA120`、`日线 MACD`、`日线 BOLL20`） |
| 12 | `webhook_channels`, `alert_rules`, `alert_states`, `notification_logs` | PK `id` / `(rule_id, security_id)` | `AES-GCM` 加密多渠道通知配置（含渠道扩展参数 `params_json`，覆盖飞书、`Telegram`、`PushPlus`、`Bark` 与通用 Webhook）、三级作用域预警规则（含 `excluded_uids_json` 及支持 `["all"]` / 显式通道 ID 数组 / `[]` 仅站内记录的 `channel_ids_json`）、盘中/收盘双阶段防重状态与通知发送重试日志 |

*注：逻辑上归属为上述 12 组核心存储实体（物理 `SQLAlchemy` ORM 拆分为 16 张规范表），统一由 `Alembic` 维护数据库迁移基线。*
