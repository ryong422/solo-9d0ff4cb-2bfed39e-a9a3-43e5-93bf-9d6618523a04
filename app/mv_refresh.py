"""每日订单汇总物化视图：样例订单维护、刷新预览与提交刷新。

数据对象（与并发沙箱的 accounts / shift_duty 互不相干）：

- ``shop_orders``：样例订单，可增删；
- ``daily_order_summary``：按营业日汇总的物化视图，报表只读它；
- ``mv_lab_meta``：演示数据是否已播种、上次发布时间等元信息。

刷新用 ``REFRESH MATERIALIZED VIEW CONCURRENTLY``，只持有物化视图上的
``ExclusiveLock``，与报表查询的 ``AccessShareLock`` 不冲突——预览和刷新期间
报表仍能立刻读到上一次提交的汇总。

预览与发布的差异都按营业日归一成同一结构::

    {"business_date": "2026-11-18", "kind": "changed",
     "before": {"order_count": 1, "total_amount": "10.00"},
     "after":  {"order_count": 2, "total_amount": "15.00"}}

- 预览：在一个 REPEATABLE READ 只读快照里，比较“当前物化视图（上次发布）”
  与“当前订单聚合（刷新后将得到的内容）”；
- 发布：在同一个事务里先读旧视图、执行并发刷新、再读新视图，得到实际差异。
  实际差异与预览差异一致才 COMMIT；不一致、刷新出错、锁超时都 ROLLBACK，
  旧汇总原样保留。
"""
from __future__ import annotations

import time
from datetime import date, datetime, timezone
from decimal import Decimal

import psycopg2

ORDERS_TABLE = "shop_orders"
SUMMARY_TABLE = "daily_order_summary"
META_TABLE = "mv_lab_meta"

SCHEMA_LOCK_KEY = 764321001
PUBLISH_LOCK_KEY = 764321002
SUMMARY_INDEX = "daily_order_summary_business_date_key"

DEFAULT_LOCK_TIMEOUT_MS = 5000
DEFAULT_STATEMENT_TIMEOUT_MS = 30000

DEMO_ORDERS = [
    (2, Decimal("128.00"), "线上订单"),
    (2, Decimal("76.50"), "门店订单"),
    (2, Decimal("45.00"), "电话订单"),
    (1, Decimal("210.00"), "线上订单"),
    (1, Decimal("99.90"), "门店订单"),
]


# ---------------------------------------------------------------- 序列化工具

def _amount(value) -> str | None:
    """金额统一成两位小数字符串，预览与发布比较时不受 Decimal 表示影响。"""
    if value is None:
        return None
    return f"{Decimal(value):.2f}"


def _cell(business_date, order_count, total_amount) -> dict:
    return {"order_count": int(order_count), "total_amount": _amount(total_amount)}


def _diff(before: dict, after: dict) -> list[dict]:
    """按营业日比较两份汇总；只返回新增 / 删除 / 改动的行。"""
    rows = []
    for day in sorted(set(before) | set(after)):
        old, new = before.get(day), after.get(day)
        if old == new:
            continue
        if old is None:
            kind = "added"
        elif new is None:
            kind = "removed"
        else:
            kind = "changed"
        rows.append({
            "business_date": day.isoformat(),
            "kind": kind,
            "before": old,
            "after": new,
        })
    return rows


def diff_key(rows: list[dict]) -> list[tuple]:
    """可比较的规范化差异（排序固定，与前端展示结构解耦）。"""
    key = []
    for row in rows:
        before, after = row.get("before"), row.get("after")
        key.append((
            row["business_date"],
            row["kind"],
            None if before is None else before["order_count"],
            None if before is None else before["total_amount"],
            None if after is None else after["order_count"],
            None if after is None else after["total_amount"],
        ))
    return sorted(key)


def normalize_expected_diff(payload) -> list[dict]:
    """校验并规范化前端回传的预览差异；结构不对抛 ValueError。"""
    if not isinstance(payload, list):
        raise ValueError("expected_diff 必须是数组")
    out = []
    for i, row in enumerate(payload):
        where = f"第 {i + 1} 行"
        if not isinstance(row, dict):
            raise ValueError(f"{where}：差异行必须是对象")
        try:
            business_date = date.fromisoformat(str(row["business_date"]))
        except (KeyError, ValueError):
            raise ValueError(f"{where}：business_date 应为 YYYY-MM-DD") from None
        kind = row.get("kind")
        if kind not in ("added", "removed", "changed"):
            raise ValueError(f"{where}：kind 应为 added / removed / changed")
        before, after = row.get("before"), row.get("after")
        if kind in ("removed", "changed") and not isinstance(before, dict):
            raise ValueError(f"{where}：kind={kind} 需要 before")
        if kind in ("added", "changed") and not isinstance(after, dict):
            raise ValueError(f"{where}：kind={kind} 需要 after")

        def side(value):
            if value is None:
                return None
            try:
                count = int(value["order_count"])
                amount = _amount(Decimal(str(value["total_amount"])))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                raise ValueError(
                    f"{where}：before/after 需要 order_count 与 total_amount") from None
            if count < 0:
                raise ValueError(f"{where}：order_count 不能为负")
            return {"order_count": count, "total_amount": amount}

        out.append({
            "business_date": business_date.isoformat(),
            "kind": kind,
            "before": side(before),
            "after": side(after),
        })
    return out


def summarize_diff(rows: list[dict], unchanged: int) -> dict:
    counts = {"added": 0, "removed": 0, "changed": 0}
    for row in rows:
        counts[row["kind"]] += 1
    return {"changed_rows": len(rows), "unchanged_days": unchanged, **counts}


# ---------------------------------------------------------------- 读聚合

def _read_summary(cur) -> dict:
    cur.execute(
        f"SELECT business_date, order_count, total_amount FROM {SUMMARY_TABLE}"
    )
    return {row[0]: _cell(*row) for row in cur.fetchall()}


def _read_aggregate(cur) -> dict:
    cur.execute(
        f"""SELECT business_date,
                   count(*)::bigint,
                   coalesce(sum(amount), 0)::numeric(14, 2)
            FROM {ORDERS_TABLE}
            GROUP BY business_date"""
    )
    return {row[0]: _cell(*row) for row in cur.fetchall()}


def _unchanged_days(before: dict, after: dict) -> int:
    return sum(1 for day in set(before) & set(after) if before[day] == after[day])


def _pg_error(exc) -> tuple[str | None, str]:
    code = getattr(exc, "pgcode", None)
    diag = getattr(exc, "diag", None)
    msg = getattr(diag, "message_primary", None) if diag else None
    return code, (msg or str(exc).strip())


# ---------------------------------------------------------------- 建表与演示数据

def ensure_schema(conninfo: dict, seed_demo: bool = True) -> None:
    """幂等地建表 / 物化视图 / 唯一索引；首次启动播种演示订单并发布一次。

    用事务级 advisory lock 串行化多个 web 进程的并发初始化。
    """
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = False
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_KEY,))

        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {ORDERS_TABLE} (
                id            bigserial PRIMARY KEY,
                business_date date NOT NULL,
                amount        numeric(12, 2) NOT NULL CHECK (amount > 0),
                note          text NOT NULL DEFAULT '',
                created_at    timestamptz NOT NULL DEFAULT now()
            )
        """)
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {META_TABLE} (
                key   text PRIMARY KEY,
                value text NOT NULL
            )
        """)
        cur.execute(f"""
            CREATE MATERIALIZED VIEW IF NOT EXISTS {SUMMARY_TABLE} AS
            SELECT business_date,
                   count(*)::bigint AS order_count,
                   coalesce(sum(amount), 0)::numeric(14, 2) AS total_amount
            FROM {ORDERS_TABLE}
            GROUP BY business_date
        """)
        cur.execute(f"""
            CREATE UNIQUE INDEX IF NOT EXISTS {SUMMARY_INDEX}
            ON {SUMMARY_TABLE} (business_date)
        """)

        cur.execute(
            "SELECT relispopulated FROM pg_class WHERE oid = %s::regclass",
            (SUMMARY_TABLE,),
        )
        row = cur.fetchone()
        populated = bool(row and row[0])

        seeded = False
        if seed_demo:
            cur.execute(f"SELECT value FROM {META_TABLE} WHERE key = 'demo_seeded'")
            if cur.fetchone() is None:
                cur.execute(f"SELECT count(*) FROM {ORDERS_TABLE}")
                if cur.fetchone()[0] == 0:
                    cur.executemany(
                        f"""INSERT INTO {ORDERS_TABLE} (business_date, amount, note)
                            VALUES (CURRENT_DATE - %s, %s, %s)""",
                        DEMO_ORDERS,
                    )
                cur.execute(
                    f"""INSERT INTO {META_TABLE} (key, value) VALUES ('demo_seeded', '1')
                        ON CONFLICT (key) DO NOTHING"""
                )
                seeded = True

        if not populated or seeded:
            # 首次建视图或刚播种：补一次普通刷新，作为“上次发布的汇总”
            cur.execute(f"REFRESH MATERIALIZED VIEW {SUMMARY_TABLE}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- 订单

def _order_row(row) -> dict:
    order_id, business_date, amount, note, created_at = row
    return {
        "id": int(order_id),
        "business_date": business_date.isoformat(),
        "amount": _amount(amount),
        "note": note,
        "created_at": created_at.isoformat(),
    }


def list_orders(conninfo: dict) -> list[dict]:
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            f"""SELECT id, business_date, amount, note, created_at
                FROM {ORDERS_TABLE}
                ORDER BY business_date DESC, id DESC"""
        )
        return [_order_row(row) for row in cur.fetchall()]
    finally:
        conn.close()


def add_order(conninfo: dict, business_date: date, amount: Decimal,
              note: str) -> int:
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            f"""INSERT INTO {ORDERS_TABLE} (business_date, amount, note)
                VALUES (%s, %s, %s) RETURNING id""",
            (business_date, amount, note),
        )
        return int(cur.fetchone()[0])
    finally:
        conn.close()


def delete_order(conninfo: dict, order_id: int) -> bool:
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(f"DELETE FROM {ORDERS_TABLE} WHERE id = %s", (order_id,))
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 报表

def report(conninfo: dict) -> dict:
    """报表查询：只读物化视图，刷新进行中也能立即返回上次发布的结果。

    汇总行与发布时间在同一个只读快照里读取，避免两次查询之间发生发布造成
    “旧数据配新时间”。
    """
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = False
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        cur = conn.cursor()
        started = time.perf_counter()
        cur.execute(
            f"""SELECT business_date, order_count, total_amount
                FROM {SUMMARY_TABLE}
                ORDER BY business_date"""
        )
        rows = [
            {"business_date": row[0].isoformat(),
             "order_count": int(row[1]),
             "total_amount": _amount(row[2])}
            for row in cur.fetchall()
        ]
        cur.execute(f"SELECT value FROM {META_TABLE} WHERE key = 'last_published_at'")
        meta = cur.fetchone()
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        conn.rollback()
        return {
            "rows": rows,
            "published_at": meta[0] if meta else None,
            "duration_ms": duration_ms,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 预览 / 发布

def preview(conninfo: dict) -> dict:
    """一致快照里的刷新预览；只读事务，不阻塞刷新与报表。"""
    started = time.perf_counter()
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = False
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        cur = conn.cursor()
        before = _read_summary(cur)
        after = _read_aggregate(cur)
    finally:
        conn.rollback()
        conn.close()

    diff_rows = _diff(before, after)
    unchanged = _unchanged_days(before, after)
    return {
        "diff": diff_rows,
        "summary": summarize_diff(diff_rows, unchanged),
        "published_days": len(before),
        "order_days": len(after),
        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def publish(conninfo: dict, expected_diff: list[dict],
            lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
            statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
            before_commit=None) -> dict:
    """执行真正的刷新并核对差异。

    事务内顺序：读旧视图 → CONCURRENTLY 刷新 → 读新视图 → 计算实际差异。
    实际差异与 ``expected_diff`` 一致才提交；否则回滚并返回 mismatch。
    任何异常（含锁超时 / 语句超时）都回滚，原汇总保持不变。

    ``before_commit`` 仅用于自测：在提交前暂停，验证此时其他连接的报表
    查询仍能立即读到旧汇总。
    """
    started = time.perf_counter()
    conn = psycopg2.connect(**conninfo)
    try:
        conn.autocommit = False
        cur = conn.cursor()
        # 两个并发发布者会互相等待同一把发布锁；锁超时后都安全回滚
        cur.execute("SELECT set_config('lock_timeout', %s, true)",
                    (f"{int(lock_timeout_ms)}ms",))
        cur.execute("SELECT set_config('statement_timeout', %s, true)",
                    (f"{int(statement_timeout_ms)}ms",))
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (PUBLISH_LOCK_KEY,))

        before = _read_summary(cur)
        cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {SUMMARY_TABLE}")
        after = _read_summary(cur)
        actual_diff = _diff(before, after)

        if diff_key(actual_diff) != diff_key(expected_diff):
            conn.rollback()
            if not actual_diff:
                message = ("实际刷新已没有差异（可能已被其他刷新发布或订单已回退），"
                           "已回滚；请重新预览确认。")
            else:
                message = "实际刷新差异与预览不一致，已回滚；请重新预览后再发布。"
            return {
                "status": "mismatch",
                "message": message,
                "actual_diff": actual_diff,
                "actual_summary": summarize_diff(
                    actual_diff, _unchanged_days(before, after)),
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            }

        if before_commit is not None:
            before_commit()

        cur.execute(
            f"""INSERT INTO {META_TABLE} (key, value)
                VALUES ('last_published_at', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
        )
        conn.commit()
        return {
            "status": "published",
            "message": "已发布：实际刷新差异与预览一致。",
            "actual_diff": actual_diff,
            "actual_summary": summarize_diff(
                actual_diff, _unchanged_days(before, after)),
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        pgcode, msg = _pg_error(exc)
        return {
            "status": "failed",
            "message": "刷新失败，已回滚；报表仍读上次发布的汇总。",
            "pgcode": pgcode,
            "error": msg,
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    finally:
        conn.close()
