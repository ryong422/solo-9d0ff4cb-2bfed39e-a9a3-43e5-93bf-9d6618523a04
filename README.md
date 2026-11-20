# 并发写入观测台 + 物化视图刷新

给数据库工程师的一个本地工具集，Docker Compose 起两个服务（PostgreSQL 16 + Flask web）：

- **隔离级别沙箱（`/`）**：同一组并发写入在不同隔离级别下会留下什么数据；
- **每日订单汇总刷新（`/summary`）**：值班 DBA 刷新 PostgreSQL 物化视图前，
  先预览哪些汇总行会变，确认后再发布。

## 隔离级别沙箱

给数据库工程师的一个小工具：在改隔离级别之前，先看看**同一组并发写入**在不同隔离级别下会留下什么数据。

两个会话（A、B）按可编辑的脚本交错执行 SQL。同一组脚本、同一份初始数据，分别在
**READ COMMITTED** 和 **SERIALIZABLE** 下各跑一轮，页面上并排展示：

- 每一步的执行时间线（完成 / 出错 / 被阻塞 / 解除阻塞）；
- 每个事务的结局（已提交 / 已回滚 / 40001 中止）；
- 两轮事务都结束后，核对查询查到的最终数据。

每步有两种推进方式：

| 模式 | 含义 |
| --- | --- |
| `complete`（默认） | 等这条语句执行完成再推进下一步 |
| `blocked` | 语句在后台执行，等数据库确认它**被另一会话阻塞**（`pg_blocking_pids()`）就推进下一步；语句仍在飞，持锁会话可以继续走完自己的 `COMMIT` |

每轮有超时（默认 5 秒）：超时立即结束本轮，取消卡住的语句并**回滚未提交的事务**。
重跑总是从“初始数据 SQL”重新开始，两轮之间、两次运行之间互不影响。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8080
```

`web` 依赖 `db` 的健康检查，数据库就绪后页面即可用。端口默认 `127.0.0.1:8080`
（本工具不做任何鉴权，会原样执行你贴的 SQL，请勿暴露到公共网络）。

- 隔离级别沙箱：http://localhost:8080/
- 每日订单汇总刷新：http://localhost:8080/summary （默认播种 5 笔演示订单）

## 页面与脚本语法

页面上三段可编辑内容：

1. **初始数据 SQL**：每轮开始前在控制连接上执行（可多条语句），负责把库重置到相同起点；
2. **交错脚本**：见下；
3. **核对查询**：两轮事务都结束后，在新连接上执行并展示结果。

交错脚本由步骤组成，每个步骤一行头部 + 一段 SQL：

```sql
@A complete
UPDATE accounts SET balance = balance - 100 WHERE id = 1;

@B blocked
UPDATE accounts SET balance = balance - 200 WHERE id = 1;

@A complete
COMMIT;
```

- 头部：`@A` 或 `@B`，模式可写 `complete` / `blocked`（也接受 `完成` / `阻塞`），省略时是 `complete`；
- 事务由引擎按本轮隔离级别自动 `BEGIN ISOLATION LEVEL ...`，**脚本里不要写 `BEGIN`**，
  用 `COMMIT` / `ROLLBACK` 结束事务；脚本结束仍未提交的事务会被引擎回滚并记在时间线里；
- 一个步骤里可以写多条语句（结果只展示最后一条的），但建议一步一条，时间线更清晰。

## 内置样例

页面顶部可一键载入：

1. **两人同时撤班（写偏斜）**：`alice`、`bob` 两人在岗，规则是“至少留一人在岗”。
   两人同时撤班：各自确认在岗人数 ≥ 2 才撤。READ COMMITTED 下两笔都成功，
   核对查询显示 `on_duty_count = 0`——**无人值守**；SERIALIZABLE 下后提交者收到
   `40001 could not serialize access`，事务中止，仍有一人在岗。
2. **行锁等待（blocked 模式）**：两个会话更新同一行。B 用 `blocked` 模式确认被 A
   阻塞即推进，让 A 先提交。READ COMMITTED 下 B 在 A 的结果上继续（余额 700）；
   SERIALIZABLE 下 B 解除阻塞时收到 40001（余额 900）。
3. **超时回滚（演示）**：B 用 `complete` 模式等 A 的行锁，而 A 的 `COMMIT` 排在 B 之后
   永远轮不到 → 本轮超时，引擎取消卡住的语句并回滚两个事务，余额保持 1000。
   超时后立刻重跑，仍从初始数据开始。

## 每日订单汇总刷新

值班 DBA 的流程：**改订单 → 预览 → 发布 → 报表更新**。

页面 `http://localhost:8080/summary`：

1. **样例订单**：可新增（营业日 / 金额 / 备注）和删除订单，写入 `shop_orders`；
2. **报表**：只读 `daily_order_summary` 物化视图，展示的是**上次发布**的汇总；
3. **预览差异**：按营业日列出刷新会带来的新增 / 删除 / 改动行，逐行显示
   订单笔数与金额的**前值 → 后值**；
4. **发布刷新**：只有在“实际刷新差异 = 预览差异”时才提交。

数据对象（与隔离级别沙箱的 `accounts` / `shift_duty` 互不相干）：

```sql
shop_orders(id, business_date, amount, note, created_at)
daily_order_summary  -- 物化视图：business_date, order_count, total_amount
                     -- 唯一索引 (business_date)，供 CONCURRENTLY 刷新使用
mv_lab_meta          -- demo_seeded / last_published_at
```

刷新语义：

- 预览在 `REPEATABLE READ READ ONLY` 快照里进行：同一时刻比较“已发布视图”
  与“当前订单聚合”，得到一致的前后值（只读事务，不影响别人）；
- 发布在**一个事务**里：读旧视图 → `REFRESH MATERIALIZED VIEW CONCURRENTLY`
  → 读新视图 → 计算实际差异。一致才 `COMMIT`；
- **订单在预览后又变动**：实际差异与预览对不上 → `ROLLBACK`，页面提示重新预览，
  报表保持旧值；
- **刷新失败**（锁超时、语句超时、任何数据库错误）→ `ROLLBACK`，物化视图保持
  上次发布的内容；
- 并发刷新只持有 `ExclusiveLock`，与报表的 `AccessShareLock` 不冲突，
  **预览和刷新期间报表查询无需等待，仍读上次发布的汇总**；
- 两个发布者并发时串行化在事务级 advisory lock 上；后到者基于最新视图重新核对，
  不会把同一份差异应用两次。

相关环境变量：`MV_LOCK_TIMEOUT_MS`（发布等锁上限，默认 5000ms；也可在请求里传
`lock_timeout_ms`），语句超时默认 30 秒。

## 自测

栈起来之后，在容器里跑两套端到端自测：

```bash
docker compose up -d --build

# 隔离级别沙箱：写偏斜两种结局、锁等待的阻塞确认与解除、超时回滚、超时后重跑、
# blocked 模式未阻塞分支、脚本解析器
docker compose exec web python tests/selftest.py

# 订单汇总刷新：预览差异、发布一致/不一致、失败回滚、刷新期间报表不阻塞、
# 并发发布、差异校验（会重建独立的 mvdemo_selftest 库）
docker compose exec web python tests/summary_selftest.py
```

也可以对着任意可达的 PostgreSQL 跑：

```bash
pip install -r app/requirements.txt
PGHOST=... PGDATABASE=... PGUSER=... PGPASSWORD=... python tests/selftest.py
PGHOST=... PGDATABASE=... PGUSER=... PGPASSWORD=... python tests/summary_selftest.py
```

## 实现要点

- `app/engine.py`：执行引擎。每个会话一条连接（`autocommit=True`，事务边界完全由
  SQL 语句控制），语句在工作线程里执行；`blocked` 模式通过控制连接轮询
  `pg_blocking_pids()` 确认阻塞；超时用 `pg_cancel` 取消在飞语句；收尾先回滚
  “没有在飞语句”的事务（可能借此解除另一会话的阻塞），再等在飞语句结束。
- 事务结局以服务器命令标签为准：`COMMIT` 一个已失败的事务时 PostgreSQL 实际返回
  `ROLLBACK`，页面会如实显示为回滚；`40001` / `40P01` 记为“已中止”。
- `app/script_parser.py`：`@A complete` / `@B blocked` 头部解析，带行号报错。
- `app/mv_refresh.py`：订单汇总的建表 / 播种、订单增删、报表查询、预览（RR 只读快照）、
  发布（事务内并发刷新 + 差异核对 + 回滚）。
- `app/main.py`：Flask 入口。沙箱的 `/api/run` 用进程内锁保证同一时刻只跑一轮；
  汇总结算接口在 `/api/summary/*`。
- `tests/selftest.py`、`tests/summary_selftest.py`：上面的两套端到端自测。

## 限制与说明

- 只支持两个会话；`blocked` 确认是 50ms 轮询，时间线精度有限；
- 引擎**不会**自动重试 40001（重试策略属于应用层，可在脚本里自行表达）；
- 单步可含多条语句，但只展示最后一条的结果；
- 初始数据 SQL 在 `postgres` 超级用户下执行，能力不设限——这是本地沙箱，不是多租户服务；
- 物化视图刷新页是单实例演示：发布串行化用事务级 advisory lock（在数据库里，
  多个 web 副本也生效，但本 compose 只起一个 web），不适合高并发生产刷新；
- 预览与发布之间没有强制顺序校验，靠“实际差异 = 预览差异”兜底：不一致就回滚；
- 报表页没有分页，订单与汇总都假定是演示规模；
- 数据不持久化：容器删除即清空（沙箱每轮重置；汇总页的订单也随容器消失）。
