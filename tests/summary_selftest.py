"""每日订单汇总刷新页的端到端自测。

覆盖：
- 预览差异（新增 / 删除 / 改动营业日、订单笔数与金额前后值）；
- 发布：实际刷新差异与预览一致 → 提交；
- 预览后订单又被改动 → 实际差异对不上 → 回滚，报表保持旧汇总；
- 刷新失败（等锁超时）→ 回滚，报表保持旧汇总，旧预览仍可重试；
- 预览 / 刷新期间报表查询不被阻塞、读到上次发布的汇总；
- 两个发布者并发：后者等待发布锁后，基于最新视图重新核对，不会重复应用旧差异；
- 订单与预览快照的一致性（预览中的“后值”等于提交后的报表）；
- 前端回传差异的校验（非法结构 / 空差异直接拒绝）。

用法（栈起来之后）：
    docker compose exec web python tests/summary_selftest.py
或对着任意可达的 PostgreSQL（会建一个独立的库 ``mvdemo_selftest``）：
    PGHOST=... PGPORT=... PGUSER=... PGPASSWORD=... python tests/summary_selftest.py

注意：自测会重建 ``mvdemo_selftest`` 库，不要指向业务库。
"""
import concurrent.futures
import os
import sys
import threading
import time
from datetime import date, timedelta
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import psycopg2  # noqa: E402
import psycopg2.extensions  # noqa: E402

import mv_refresh  # noqa: E402
from db import conninfo  # noqa: E402

FAILURES = []
TEST_DB = "mvdemo_selftest"


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def admin_conn():
    params = dict(conninfo())
    params["dbname"] = "postgres"
    conn = psycopg2.connect(**params)
    conn.autocommit = True
    return conn


def reset_test_db():
    p = conninfo()
    admin = admin_conn()
    cur = admin.cursor()
    cur.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
        (TEST_DB,),
    )
    cur.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}"')
    cur.execute(f'CREATE DATABASE "{TEST_DB}"')
    admin.close()
    p["dbname"] = TEST_DB
    return p


def admin_sql(ci, sql):
    conn = psycopg2.connect(**ci)
    conn.autocommit = True
    try:
        cur = conn.cursor()
        cur.execute(sql)
        return cur.fetchall()
    finally:
        conn.close()


def fresh_setup():
    """空库 → 建表 / 视图 / 演示订单，返回已发布的基线报表。"""
    ci = reset_test_db()
    mv_refresh.ensure_schema(ci, seed_demo=True)
    return ci


def baseline_days(ci):
    return {row["business_date"]: {"order_count": row["order_count"],
                                   "total_amount": row["total_amount"]}
            for row in mv_refresh.report(ci)["rows"]}


def days_ago(n):
    return date.today() - timedelta(days=n)


def test_schema_and_seed():
    print("== 初始化与演示数据 ==")
    ci = fresh_setup()
    report = mv_refresh.report(ci)
    check("首次启动播种 5 笔演示订单并已发布",
          sum(r["order_count"] for r in report["rows"]) == 5, str(report["rows"]))
    check("演示订单覆盖 2 个营业日", len(report["rows"]) == 2, str(report["rows"]))
    check("首次发布尚未记录发布时间", report["published_at"] is None)
    check("无改动时预览为空", mv_refresh.preview(ci)["diff"] == [])
    # 幂等：再次初始化不会重复播种
    mv_refresh.ensure_schema(ci, seed_demo=True)
    check("再次初始化不会重复播种", len(mv_refresh.list_orders(ci)) == 5)


def test_preview_kinds():
    print("== 预览：新增 / 删除 / 改动 ==")
    ci = fresh_setup()
    base = baseline_days(ci)
    older_day = days_ago(2)      # 已有：3 笔 / 249.50
    newer_day = days_ago(1)      # 已有：2 笔 / 309.90
    new_day = days_ago(10)       # 新增营业日

    mv_refresh.add_order(ci, new_day, Decimal("12.30"), "新营业日")
    mv_refresh.add_order(ci, older_day, Decimal("0.70"), "追加一笔")  # 3→4 笔，249.50→250.20

    order_ids = [o["id"] for o in mv_refresh.list_orders(ci)
                 if o["business_date"] == newer_day.isoformat()]
    for order_id in order_ids:  # 整日删空
        mv_refresh.delete_order(ci, order_id)

    view = mv_refresh.preview(ci)
    by_day = {row["business_date"]: row for row in view["diff"]}
    check("预览恰好 3 个营业日有差异", len(view["diff"]) == 3, str(view["diff"]))
    added = by_day.get(new_day.isoformat())
    check("新增营业日：before 为空，after = 1 笔 / 12.30",
          added and added["kind"] == "added" and added["before"] is None
          and added["after"] == {"order_count": 1, "total_amount": "12.30"},
          str(added))
    removed = by_day.get(newer_day.isoformat())
    check("删除营业日：after 为空，before = 2 笔 / 309.90",
          removed and removed["kind"] == "removed" and removed["after"] is None
          and removed["before"] == {"order_count": 2, "total_amount": "309.90"},
          str(removed))
    changed = by_day.get(older_day.isoformat())
    check("改动营业日：3 笔 / 249.50 → 4 笔 / 250.20",
          changed and changed["kind"] == "changed"
          and changed["before"] == {"order_count": 3, "total_amount": "249.50"}
          and changed["after"] == {"order_count": 4, "total_amount": "250.20"},
          str(changed))
    check("预览不改动已发布报表", baseline_days(ci) == base)


def test_publish_matches_preview():
    print("== 发布：实际差异与预览一致 ==")
    ci = fresh_setup()
    mv_refresh.add_order(ci, days_ago(1), Decimal("10.00"), "追加")
    mv_refresh.delete_order(ci, mv_refresh.list_orders(ci)[-1]["id"])
    view = mv_refresh.preview(ci)
    result = mv_refresh.publish(ci, view["diff"])
    check("发布状态为 published", result["status"] == "published", str(result))
    check("发布回显的实际差异与预览逐行一致",
          mv_refresh.diff_key(result["actual_diff"]) == mv_refresh.diff_key(view["diff"]),
          str(result.get("actual_diff")))
    report = baseline_days(ci)
    expected = {row["business_date"]: {"order_count": row["after"]["order_count"],
                                       "total_amount": row["after"]["total_amount"]}
                for row in view["diff"]}
    actual = {day: {"order_count": row["order_count"],
                    "total_amount": row["total_amount"]}
              for day, row in report.items()}
    check("发布后报表 = 预览给出的“后值”",
          all(actual.get(day) == val for day, val in expected.items()), str(actual))
    check("发布后再次预览为空", mv_refresh.preview(ci)["diff"] == [])
    check("发布记录了发布时间", mv_refresh.report(ci)["published_at"] is not None)


def test_publish_mismatch_rolls_back():
    print("== 发布：预览后订单又变动 → 不一致回滚 ==")
    ci = fresh_setup()
    mv_refresh.add_order(ci, days_ago(1), Decimal("10.00"), "预览前")
    view = mv_refresh.preview(ci)
    before = baseline_days(ci)

    # 预览之后又插一笔：实际刷新结果会比预览多
    mv_refresh.add_order(ci, days_ago(1), Decimal("5.00"), "预览后偷偷加单")
    result = mv_refresh.publish(ci, view["diff"])
    check("发布状态为 mismatch", result["status"] == "mismatch", str(result))
    check("提示重新预览", "重新预览" in result["message"])
    check("回滚后报表保持上次发布的结果", baseline_days(ci) == before)
    check("实际差异反映了多出来的那笔订单",
          any(row["after"] and row["after"]["order_count"] == 4
              for row in result["actual_diff"]), str(result.get("actual_diff")))

    # 重新预览后即可正常发布
    view2 = mv_refresh.preview(ci)
    result2 = mv_refresh.publish(ci, view2["diff"])
    check("重新预览后发布成功", result2["status"] == "published", str(result2))


def test_publish_allowed_when_orders_changed_but_diff_same():
    print("== 发布：订单有变动但实际差异不变 → 仍可发布 ==")
    ci = fresh_setup()
    mv_refresh.add_order(ci, days_ago(1), Decimal("10.00"), "预览前")
    view = mv_refresh.preview(ci)

    # 预览之后订单表确实发生了增、删（净效果为 0），差异与预览一致
    temp_id = mv_refresh.add_order(ci, days_ago(30), Decimal("1.00"), "临时订单")
    mv_refresh.delete_order(ci, temp_id)
    check("订单表在预览后发生过增删",
          all(o["id"] != temp_id for o in mv_refresh.list_orders(ci)))

    result = mv_refresh.publish(ci, view["diff"])
    check("实际差异仍与预览一致 → 发布成功",
          result["status"] == "published", str(result))
    check("发布后报表 = 预览的后值", mv_refresh.preview(ci)["diff"] == [])


def test_publish_failure_preserves_result():
    print("== 发布：刷新失败（等锁超时）→ 保留原结果 ==")
    ci = fresh_setup()
    mv_refresh.add_order(ci, days_ago(1), Decimal("20.00"), "待发布")
    view = mv_refresh.preview(ci)
    before = baseline_days(ci)

    blocker = psycopg2.connect(**ci)
    try:
        blocker.autocommit = False
        blocker.cursor().execute(
            f"LOCK TABLE {mv_refresh.ORDERS_TABLE} IN ACCESS EXCLUSIVE MODE"
        )
        result = mv_refresh.publish(ci, view["diff"], lock_timeout_ms=400)
        check("发布状态为 failed", result["status"] == "failed", str(result))
        check("失败带出 55P03 锁超时", result.get("pgcode") == "55P03", str(result))
        check("失败未提交：报表保持上次发布的结果", baseline_days(ci) == before)
    finally:
        blocker.rollback()
        blocker.close()

    # 锁释放后，之前的预览仍然有效，可以直接重试
    result2 = mv_refresh.publish(ci, view["diff"])
    check("锁释放后用同一预览重试即可发布", result2["status"] == "published", str(result2))


def test_report_during_preview_and_refresh():
    print("== 预览 / 刷新期间报表不被阻塞 ==")
    ci = fresh_setup()
    mv_refresh.add_order(ci, days_ago(1), Decimal("33.00"), "大刷新前的改动")
    before = baseline_days(ci)
    view = mv_refresh.preview(ci)

    def report_probe(n):
        lat, last = [], None
        for _ in range(n):
            t0 = time.perf_counter()
            last = mv_refresh.report(ci)
            lat.append(time.perf_counter() - t0)
        return lat, last

    # 预览期间：并发跑预览与报表
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        preview_err = []
        for _ in range(20):
            futs = [pool.submit(mv_refresh.preview, ci) for _ in range(2)]
            futs.append(pool.submit(report_probe, 5))
            for fut in futs[:2]:
                try:
                    fut.result()
                except Exception as exc:
                    preview_err.append(exc)
        check("并发预览无错误", not preview_err, str(preview_err[:1]))

    # 刷新期间：在 publish 提交前暂停，此时报表必须读到旧值且不等待
    entered = threading.Event()
    release = threading.Event()
    pub_result = {}

    def run_publish():
        try:
            pub_result.update(mv_refresh.publish(
                ci, view["diff"],
                before_commit=lambda: (entered.set(), release.wait(10)),
            ))
        except Exception as exc:  # pragma: no cover - 自测保护
            pub_result["exc"] = str(exc)

    th = threading.Thread(target=run_publish)
    th.start()
    check("发布已走到“刷新完成、待提交”的暂停点", entered.wait(10))
    lat, last = report_probe(10)
    check("刷新待提交期间报表仍读到上次发布的汇总",
          {r["business_date"]: {"order_count": r["order_count"],
                                "total_amount": r["total_amount"]}
           for r in last["rows"]} == before, str(last["rows"]))
    check("刷新期间报表查询延迟 < 200ms（未被锁阻塞）",
          max(lat) < 0.2, f"max {max(lat)*1000:.1f}ms")
    release.set()
    th.join(15)
    check("发布随后正常提交", pub_result.get("status") == "published", str(pub_result))

    after = baseline_days(ci)
    check("提交后报表读到新值", after != before)


def test_concurrent_publish_and_validation():
    print("== 并发发布与差异校验 ==")
    ci = fresh_setup()
    mv_refresh.add_order(ci, days_ago(1), Decimal("7.00"), "并发发布")
    view = mv_refresh.preview(ci)
    before = baseline_days(ci)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(mv_refresh.publish, ci, view["diff"]) for _ in range(2)]
        results = [f.result() for f in futs]
    statuses = sorted(r["status"] for r in results)
    check("两个并发发布只有一个真正提交，另一个因差异对不上回滚",
          statuses == ["mismatch", "published"], str(statuses))
    check("并发发布后报表只前进一次（= 预览的后值）",
          baseline_days(ci) != before and mv_refresh.preview(ci)["diff"] == [])

    for bad in ("not-a-list", [{"business_date": "2026-13-01", "kind": "added"}],
                [{"business_date": "2026-11-17", "kind": "removed"}]):
        try:
            mv_refresh.normalize_expected_diff(bad)
            check(f"非法差异被拒绝：{bad!r}", False)
        except ValueError:
            check(f"非法差异被拒绝：{type(bad).__name__}", True)


def test_remove_all_orders():
    print("== 边界：删光所有订单 → 发布后汇总为空 ==")
    ci = fresh_setup()
    for order in mv_refresh.list_orders(ci):
        mv_refresh.delete_order(ci, order["id"])
    view = mv_refresh.preview(ci)
    kinds = {row["kind"] for row in view["diff"]}
    check("预览把每个已发布营业日都标为删除",
          kinds == {"removed"} and len(view["diff"]) == view["published_days"],
          str(view["diff"]))
    result = mv_refresh.publish(ci, view["diff"])
    check("删光订单后发布成功", result["status"] == "published", str(result))
    check("发布后报表为空", mv_refresh.report(ci)["rows"] == [])
    check("再预览无差异", mv_refresh.preview(ci)["diff"] == [])


def main():
    print(f"测试库：{TEST_DB} @ {conninfo()['host']}:{conninfo()['port']}")
    test_schema_and_seed()
    test_preview_kinds()
    test_publish_matches_preview()
    test_publish_mismatch_rolls_back()
    test_publish_allowed_when_orders_changed_but_diff_same()
    test_publish_failure_preserves_result()
    test_report_during_preview_and_refresh()
    test_concurrent_publish_and_validation()
    test_remove_all_orders()
    print()
    if FAILURES:
        print(f"共 {len(FAILURES)} 项失败：")
        for name in FAILURES:
            print("  -", name)
        return 1
    print("全部自测通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
