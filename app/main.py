"""Flask 入口：隔离级别沙箱页面 + 每日订单汇总刷新页。

环境变量：PGHOST / PGPORT / PGDATABASE / PGUSER / PGPASSWORD / PORT / MV_LOCK_TIMEOUT_MS
"""
import os
import threading
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import Flask, jsonify, render_template, request

import mv_refresh
from db import conninfo
from engine import run_experiment
from presets import PRESETS
from script_parser import ScriptError, parse_script

app = Flask(__name__)

# 所有请求共用一个沙箱库，同一时刻只允许跑一轮实验，避免互相重置数据
RUN_LOCK = threading.Lock()

DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 60.0
MAX_NOTE_LEN = 200


# ---------------------------------------------------------------- 隔离级别沙箱

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/presets")
def get_presets():
    return jsonify(PRESETS)


@app.post("/api/run")
def run():
    body = request.get_json(force=True, silent=True) or {}
    init_sql = (body.get("init_sql") or "").strip()
    script = (body.get("script") or "").strip()
    check_sql = (body.get("check_sql") or "").strip()
    try:
        timeout_s = float(body.get("timeout_s") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT
    timeout_s = min(max(timeout_s, 1.0), MAX_TIMEOUT)

    if not init_sql:
        return jsonify({"error": "初始数据 SQL 不能为空"}), 400
    if not check_sql:
        return jsonify({"error": "核对查询不能为空"}), 400
    try:
        steps = parse_script(script)
    except ScriptError as exc:
        return jsonify({"error": f"脚本解析失败：{exc}"}), 400

    if not RUN_LOCK.acquire(blocking=False):
        return jsonify({"error": "已有实验正在运行，请稍候（所有会话共用一个沙箱库）"}), 409
    try:
        rounds = run_experiment(conninfo(), init_sql, steps, check_sql, timeout_s)
    finally:
        RUN_LOCK.release()
    return jsonify({"rounds": rounds, "timeout_s": timeout_s})


# ---------------------------------------------------------------- 订单汇总刷新

@app.get("/summary")
def summary_page():
    return render_template("summary.html")


@app.get("/api/summary/orders")
def summary_orders():
    try:
        return jsonify({"orders": mv_refresh.list_orders(conninfo())})
    except Exception as exc:
        return jsonify({"error": f"读取订单失败：{exc}"}), 500


@app.post("/api/summary/orders")
def summary_add_order():
    body = request.get_json(force=True, silent=True) or {}
    raw_date = body.get("business_date")
    note = body.get("note")
    raw_date = raw_date.strip() if isinstance(raw_date, str) else ""
    note = note.strip() if isinstance(note, str) else ""
    try:
        business_date = date.fromisoformat(raw_date)
    except ValueError:
        return jsonify({"error": "营业日格式应为 YYYY-MM-DD"}), 400
    try:
        amount = Decimal(str(body.get("amount")))
    except (InvalidOperation, TypeError, ValueError):
        return jsonify({"error": "金额必须是数字"}), 400
    if not amount.is_finite() or not (0 < amount < Decimal("1000000000")):
        return jsonify({"error": "金额必须大于 0 且小于 10 亿"}), 400
    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount <= 0:
        return jsonify({"error": "金额按分四舍五入后必须大于 0"}), 400
    if len(note) > MAX_NOTE_LEN:
        return jsonify({"error": f"备注最长 {MAX_NOTE_LEN} 字"}), 400
    try:
        order_id = mv_refresh.add_order(conninfo(), business_date, amount, note)
    except Exception as exc:
        return jsonify({"error": f"新增订单失败：{exc}"}), 500
    return jsonify({"id": order_id}), 201


@app.delete("/api/summary/orders/<int:order_id>")
def summary_delete_order(order_id: int):
    try:
        deleted = mv_refresh.delete_order(conninfo(), order_id)
    except Exception as exc:
        return jsonify({"error": f"删除订单失败：{exc}"}), 500
    if not deleted:
        return jsonify({"error": "订单不存在（可能已被其他标签页删除）"}), 404
    return jsonify({"deleted": order_id})


@app.get("/api/summary/report")
def summary_report():
    try:
        return jsonify(mv_refresh.report(conninfo()))
    except Exception as exc:
        return jsonify({"error": f"报表查询失败：{exc}"}), 500


@app.post("/api/summary/preview")
def summary_preview():
    try:
        return jsonify(mv_refresh.preview(conninfo()))
    except Exception as exc:
        return jsonify({"error": f"预览失败：{exc}"}), 500


@app.post("/api/summary/publish")
def summary_publish():
    body = request.get_json(force=True, silent=True) or {}
    try:
        expected = mv_refresh.normalize_expected_diff(body.get("expected_diff"))
    except ValueError as exc:
        return jsonify({"error": f"预览差异无效：{exc}；请重新预览"}), 400
    if not expected:
        return jsonify({"error": "预览差异为空，无需刷新；如订单已变动，请重新预览"}), 400

    try:
        lock_timeout_ms = int(body.get("lock_timeout_ms")
                              or os.environ.get("MV_LOCK_TIMEOUT_MS")
                              or mv_refresh.DEFAULT_LOCK_TIMEOUT_MS)
    except (TypeError, ValueError):
        lock_timeout_ms = mv_refresh.DEFAULT_LOCK_TIMEOUT_MS
    lock_timeout_ms = min(max(lock_timeout_ms, 200), 60000)

    try:
        result = mv_refresh.publish(conninfo(), expected,
                                    lock_timeout_ms=lock_timeout_ms)
    except Exception as exc:
        return jsonify({"status": "failed", "message": f"刷新失败：{exc}"}), 500
    return jsonify(result)


def bootstrap():
    """页面可用前建好表、视图与演示订单（容器启动时调用）。"""
    mv_refresh.ensure_schema(conninfo())


if __name__ == "__main__":
    bootstrap()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
