#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
夜间大批量批改的临时样例数据脚本（演示用，可重复执行、可一键清理）。

作用
----
向维修单表补充一批“临时样例维修单”（单号前缀 WX-DEMO-），用于在网页上演示
一次性勾选上千张单（如 2000 张）走批量批改 /api/batch-edit 的效果。
样例数据不写任何 commits/commit_changes 台账，仅是 repair_orders 里的普通单据；
清理时只删除 WX-DEMO- 前缀的样例单，内置 6 张 WX-2026-* 单据不受影响。

用法
----
    # 写入 2000 张样例单（默认；已存在则幂等跳过，不会重复插入）
    python3 scripts/seed_demo.py
    python3 scripts/seed_demo.py --count 2000

    # 清理本次临时样例（删除全部 WX-DEMO-* 单据）
    python3 scripts/seed_demo.py --clean

数据库路径取环境变量 REPAIR_DB_PATH，缺省为仓库 data/repair.db；
Docker Compose 部署后可在容器内执行：
    docker compose exec repair-undo python3 scripts/seed_demo.py
    docker compose exec repair-undo python3 scripts/seed_demo.py --clean
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "data" / "repair.db"

DEMO_PREFIX = "WX-DEMO-"
PRIORITIES = ["低", "中", "高", "紧急"]
GROUPS = ["一组", "二组", "三组", "四组", "未分配"]
STATUSES = ["待处理", "处理中", "已挂起", "已完成", "已取消"]


def _db_path() -> Path:
    return Path(os.environ.get("REPAIR_DB_PATH") or DEFAULT_DB_PATH)


def seed(count: int) -> int:
    """幂等写入 count 张样例单，返回本次新插入的张数。"""
    if count <= 0:
        raise SystemExit("--count 必须是正整数")
    path = _db_path()
    if not path.exists():
        raise SystemExit(f"数据库不存在：{path}，请先启动应用完成初始化建表。")

    conn = sqlite3.connect(str(path), timeout=10)
    try:
        existing = conn.execute(
            "SELECT COUNT(*) FROM repair_orders WHERE order_no LIKE ?",
            (DEMO_PREFIX + "%",),
        ).fetchone()[0]
        if existing >= count:
            print(f"已存在 {existing} 张样例单（>= 目标 {count}），无需重复插入。")
            return 0

        max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM repair_orders").fetchone()[0]
        start_seq = existing  # 已有的样例单序号之后继续编号，保证 order_no 唯一
        ts = "2026-12-04 02:00:00"
        rows = []
        for i in range(count - existing):
            seq = start_seq + i + 1
            oid = max_id + i + 1
            order_no = f"{DEMO_PREFIX}{seq:06d}"
            rows.append(
                (
                    oid,
                    order_no,
                    f"夜间批量样例维修单 #{seq:06d}",
                    PRIORITIES[seq % len(PRIORITIES)],
                    GROUPS[seq % len(GROUPS)],
                    STATUSES[seq % len(STATUSES)],
                    "",
                    "仅供大批量批改网页演示的临时样例，可用 seed_demo.py --clean 清理。",
                    ts,
                    ts,
                )
            )
        conn.executemany(
            """INSERT INTO repair_orders
               (id, order_no, title, priority, handling_group, status, assignee,
                description, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        conn.commit()
        inserted = len(rows)
        total = conn.execute(
            "SELECT COUNT(*) FROM repair_orders WHERE order_no LIKE ?",
            (DEMO_PREFIX + "%",),
        ).fetchone()[0]
        print(f"已插入 {inserted} 张临时样例单，当前样例单合计 {total} 张（库：{path}）。")
        return inserted
    finally:
        conn.close()


def clean() -> int:
    """删除全部 WX-DEMO-* 样例单，返回删除张数。"""
    path = _db_path()
    if not path.exists():
        raise SystemExit(f"数据库不存在：{path}")
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        cur = conn.execute(
            "DELETE FROM repair_orders WHERE order_no LIKE ?", (DEMO_PREFIX + "%",)
        )
        conn.commit()
        print(f"已清理 {cur.rowcount} 张临时样例单（{DEMO_PREFIX}*），内置单据未受影响（库：{path}）。")
        return cur.rowcount
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="大批量批改网页演示用的临时样例数据")
    parser.add_argument("--count", type=int, default=2000, help="样例单目标张数，默认 2000")
    parser.add_argument("--clean", action="store_true", help="删除全部 WX-DEMO-* 临时样例单")
    args = parser.parse_args(argv)
    if args.clean:
        clean()
    else:
        seed(args.count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
