"""PostgreSQL 连接参数（环境变量）：PGHOST / PGPORT / PGDATABASE / PGUSER / PGPASSWORD。"""
from __future__ import annotations

import os


def conninfo() -> dict:
    return {
        "host": os.environ.get("PGHOST", "localhost"),
        "port": int(os.environ.get("PGPORT", "5432")),
        "dbname": os.environ.get("PGDATABASE", "sandbox"),
        "user": os.environ.get("PGUSER", "postgres"),
        "password": os.environ.get("PGPASSWORD", ""),
        "connect_timeout": 10,
    }
