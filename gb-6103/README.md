# 桐驿充电·换站批次验收

逐站登记枪口，隔离编号冲突以及检测未过的站点，同批其他站点仍可交接。

## 业务流程

1. 换站交接
2. 站点与枪口
3. 分站验收
4. 送电核对单

PostgreSQL 对站点和枪口写入建立真实 SAVEPOINT，站内原子回退、批内继续。

桐驿公共充电运维组接收安装方调试台账，各站需独立核对站号和枪口检测资料，再交接送电调度。手工登记时，重复枪口常在后续巡视才发现，错站需要逐条撤销，同一批多个现场的移交时间被绑定。

08:30 收到 TY-1124-站批，08:35 核对四个站号，08:40 录入枪口序列和检测值，08:45 设定演练下限 1000 kΩ，08:50 后台逐站入表，08:52 核对两个通过站与两次搁置，09:05 导出交班单。

使用 PostgreSQL 主键检测重复，保存点覆盖站表与所有枪口写入，有质量失败也回滚。同批剩余通过站可以使用已回滚站曾尝试写入的枪口编号。默认通过 TY-S11、TY-S14，登记 3 个枪口。绝缘下限为模拟调试参数，整批使用数据库暂存表与最终结果快照，供验收培训。

## 启动

```sh
cp -n .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
```

打开 <http://localhost:18252>。OpenAPI 在 <http://localhost:19252/docs>，数据库映射到本机 17752。所有暴露端口只绑定回环地址。Compose 启动 frontend、backend、worker、db、redis，各自通过健康探针检查。数据库、Redis 和共享产物目录各有命名卷；任务状态及导出内容以数据库中的证据为准。

首次启动时幂等载入演示数据。手动载入可运行 `docker compose exec -T backend python -m scripts.seed_demo`。常规停止可用 `docker compose down`。验收环境清理才加 `-v`，它会删除本项目的数据卷。

## 角色与交接

演示账号共用口令 `Demo-DbWorkbench-2026`。

| 登录名 | 角色 | 可执行操作 |
|---|---|---|
| operator | 资料操作员 | 登记业务资料、设置「绝缘读数下限（kΩ）」、提交、查看和下载结果 |
| reviewer | 业务复核员 | 查看执行证据、签署单次复核、下载交接单 |
| viewer | 只读观察员 | 查看资料、执行结果及审计，下载证据 |

选用「TY-1124-站批」对应的演示资料，保存一份复演资料，再以默认参数 1000 提交。worker 保存结果摘要、业务明细和 SHA-256。复核员登录后在「送电核对单」签署。

## 开发说明

| 部分 | 实现 |
|---|---|
| 前端 | 原生 HTML、CSS、JavaScript ES Modules、Nginx |
| 后端 | Python 3.11、FastAPI、SQLAlchemy、JWT |
| 数据库 | PostgreSQL 16 |
| 后台执行 | Redis 通知、数据库持久任务队列和行锁、Python worker |

从 `backend/src/domain/scenario.py` 修改业务入口和演示口径，运行 `docker compose up -d --build --wait` 查看变更。数据库表结构在 `backend/src/models` 和 `backend/migrations`，输入模型在 `backend/src/schemas`。业务页和请求接口在 `frontend/src/pages`、`frontend/src/api`。资料、执行、复核三个工作流实体各有独立表和 API；场景输入及结果保留在所属资料和批次中。

角色枚举在 `backend/src/constants/roles.py`、`frontend/src/constants/roles.js`，用于服务端访问控制、账号初始化、前端导航与签署。批次状态在 `backend/src/constants/job_state.py`、`frontend/src/constants/states.js`，用于队列、状态 API、状态标记与轮询。登记、提交、完成和签署事件写入审计表。

`COMPOSE_PROJECT_NAME` 设置栈名，`FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT` 设置端口。通过 `DB_PASSWORD`、`JWT_SECRET`、`DEMO_PASSWORD` 配置本地凭据。设置 `SEED_DEMO=false` 可关闭演示数据载入，此时数据库初始没有演示账号。数据库密码调整后，已有数据卷需在数据库内同步修改用户密码。

## 操作记录按月分表与在线迁移

站点登记、送验（提交执行/执行完成）和签核都经 `src/services/audit_store.py` 写操作记录，保留全局单调的原编号 `id`。旧数据从单表 `audit_events` 在线迁到按月分表 `audit_events_part`，迁移期间业务不停写。

### 表与归属月

- `audit_events`：迁移期的写入主表，切换后冻结为历史表。
- `audit_events_part`：PostgreSQL 声明式 `RANGE` 分区父表，按归属月 `bucket`（UTC，`YYYY-MM`）分区，主键 `(bucket, id)`，`id` 与旧表一一对应；每月分区由 `audit_ensure_partition` 按需幂等创建（含下月）。SQLite/MySQL 用每月实体表加 `audit_events_part` 并集视图模拟同一接口。
- `audit_migration_state`：单例行迁移台账，记录阶段、断点 `last_id`、双方行数、逐月对账摘要和切换时间。

阶段机：`not_started → running → backfilled → switched`，任何一步中断落 `failed` 并保留 `last_id`，重跑从断点续传。

### 查询接口（游标分页）

`GET /audit?limit=&cursor=`：

- 首次不带 `cursor`：按打开瞬间已入库的最大 `id` 冻结高水位，并固定数据来源（迁移期读旧表、切换后读分表），游标经 `X-Next-Cursor` 响应头返回。
- 后续带 `cursor`：在同一次查阅里按原编号倒序向前翻，续页用严格 `id < 上页末笔`，跨月分表也只认 `id` 衔接，不漏不重，直到最早一笔（不再返回 `X-Next-Cursor`）。
- 查阅进行中并发写入的新记录不进入本次查阅（留给下一次查阅）；切换前发出去的游标带着 `legacy` 来源，切换后仍可把翻到一半的查阅接着翻完。
- `GET /audit/migration`：查看迁移台账，供运维确认对账结果与是否已切换。

### 迁移运行方式

迁移器设计为可被定时任务反复调用，幂等且可重入；也可手动执行：

```sh
# 执行一轮：从断点续跑，逐月对账通过后原子切换；已切换则直接返回
docker compose exec -T backend python -m scripts.migrate_audit
# 只看台账不改动
docker compose exec -T backend python -m scripts.migrate_audit --status
```

关键保证：

- **照常写入**：迁移期旧表新行由 `AFTER INSERT` 触发器（便携方言为应用层双写）实时镜像进分表，与后台回填都按 `id` 幂等（`ON CONFLICT DO NOTHING`），互不覆盖。
- **可恢复**：每搬一批提交并推进 `last_id`，进程中断后下一轮从该断点继续。
- **对账才切换**：按归属月逐桶比对旧表与分表的行数和 SHA-256 内容摘要，任一桶缺失或不符都拒绝切换并置 `failed`；切换事务内加表锁再复核尾部增量，最后把镜像触发器换成改路由触发器。
- **不打断旧查阅**：切换只改变新写入落点与新查阅来源，旧游标继续读冻结的旧表。

`AUDIT_MIGRATE_BATCH` 控制每批回填行数（默认 500）。

## 验收范围

各站通过真实保存点独立验收。演练的数据表在事务结束时清理。 当前界面用 JSON 编辑业务资料，以 JSON 下载证据。过程和截图保存在批次的 [验收记录](../../test-artifacts/gb-6103/TESTING.md)。

操作记录分表与在线迁移的回归用例位于 `backend/tests/`，无需外部数据库或 Redis：用 SQLite 便携方言覆盖游标分页不漏不重、快照隔离、断点续传、逐月对账拦截、切换后路由以及切换前旧游标续翻。本地执行：

```sh
cd backend
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

[MIT License](LICENSE)
