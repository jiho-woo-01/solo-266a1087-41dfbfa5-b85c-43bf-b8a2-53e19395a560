# -*- coding: utf-8 -*-
"""
维修单事务撤销台（Flask + SQLite）

业务背景
--------
数据库运维曾用“一笔事务”批量调整了若干维修单的「优先级」和「处理组」（内置种子提交
TX-000001，即那笔误操作）。本应用提供：

1. 维修单列表与内置数据；
2. 网页批量批改「优先级 / 处理组」，整批一个事务，生成提交号（TX-00000x）；
3. 单独更正一张维修单（可改优先级、处理组、状态、经办人、标题、描述），同样生成提交号；
4. 凭提交号撤销：
   - 只还原该事务“实际改变”的字段（commit_changes 中的旧值镜像），不触碰其他字段；
   - 若任一待还原字段在该提交之后被任何后续提交改过（即使值又改回），整笔撤销拒绝，
     并列出全部冲突；
   - 同一提交重复撤销只返回首次撤销的结果（undo_records 唯一约束 + 结果 JSON 留存）。

存储：SQLite，默认 <仓库>/data/repair.db，可用环境变量 REPAIR_DB_PATH 覆盖。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for, flash

# ---------------------------------------------------------------------------
# 大批量批改的 SQL 体量约束
# ---------------------------------------------------------------------------
# SQLite 单条语句的绑定参数上限（较新版本通常为 32766，保守按 999 处理）。
# 临时表批量写入按该上限分块，保证任何单条 SQL 的参数个数都不超限。
SQL_PARAM_LIMIT = 999
# 临时表每写入一个 id 只占 1 个参数，块大小直接取参数上限，2000 个 id 仅需 3 条 INSERT。
BATCH_ID_CHUNK = SQL_PARAM_LIMIT
# 批改整笔事务允许执行的 SQL 语句数上限（含临时表操作与 BEGIN/COMMIT，不含随后的页面查询）。
BATCH_SQL_BUDGET = 200

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "repair.db"

# ---------------------------------------------------------------------------
# 字段元数据：白名单驱动，避免把表单字段直接拼进 SQL
# ---------------------------------------------------------------------------

FIELD_SPECS: dict[str, dict[str, Any]] = {
    "priority": {
        "label": "优先级",
        "column": "priority",
        "input": "select",
        "options": ["低", "中", "高", "紧急"],
        "maxlen": 10,
    },
    "handling_group": {
        "label": "处理组",
        "column": "handling_group",
        "input": "select",
        "options": ["一组", "二组", "三组", "四组", "未分配"],
        "maxlen": 10,
    },
    "status": {
        "label": "状态",
        "column": "status",
        "input": "select",
        "options": ["待处理", "处理中", "已挂起", "已完成", "已取消"],
        "maxlen": 10,
    },
    "assignee": {
        "label": "经办人",
        "column": "assignee",
        "input": "text",
        "maxlen": 50,
    },
    "title": {
        "label": "维修单标题",
        "column": "title",
        "input": "text",
        "maxlen": 100,
    },
    "description": {
        "label": "问题描述",
        "column": "description",
        "input": "textarea",
        "maxlen": 500,
    },
}

# 批量批改页只开放这两个字段（与误提交涉及的字段一致）
BATCH_FIELDS: list[str] = ["priority", "handling_group"]

KIND_LABELS = {
    "seed-mistake": "误操作种子提交",
    "batch-edit": "网页批量批改",
    "single-edit": "单张更正",
}


class EditError(Exception):
    """表单/接口输入或业务规则错误（路由层映射为 400 与页面提示）。"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 数据库 schema 与内置种子数据
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS repair_orders (
    id              INTEGER PRIMARY KEY,
    order_no        TEXT    NOT NULL UNIQUE,
    title           TEXT    NOT NULL,
    priority        TEXT    NOT NULL DEFAULT '中',
    handling_group  TEXT    NOT NULL DEFAULT '未分配',
    status          TEXT    NOT NULL DEFAULT '待处理',
    assignee        TEXT    NOT NULL DEFAULT '',
    description     TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- 每一笔“提交”（批量批改 / 单张更正 / 内置误提交）一行，提交号全局递增
CREATE TABLE IF NOT EXISTS commits (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_no  TEXT    NOT NULL UNIQUE,
    kind       TEXT    NOT NULL,
    note       TEXT    NOT NULL DEFAULT '',
    actor      TEXT    NOT NULL DEFAULT 'web',
    created_at TEXT    NOT NULL
);

-- 字段级前后镜像：只记录该事务“实际发生变化”的 (单, 字段)
CREATE TABLE IF NOT EXISTS commit_changes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_seq   INTEGER NOT NULL REFERENCES commits(seq),
    commit_no    TEXT    NOT NULL,
    order_id     INTEGER NOT NULL REFERENCES repair_orders(id),
    order_no     TEXT    NOT NULL,
    field_name   TEXT    NOT NULL,
    field_label  TEXT    NOT NULL,
    old_value    TEXT    NOT NULL,
    new_value    TEXT    NOT NULL,
    UNIQUE (commit_seq, order_id, field_name)
);

-- 撤销成功的留痕：一个提交最多一条，重复撤销直接回放这里的结果
CREATE TABLE IF NOT EXISTS undo_records (
    commit_no    TEXT PRIMARY KEY REFERENCES commits(commit_no),
    status       TEXT NOT NULL DEFAULT 'undone',
    result_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- 每次撤销请求的审计日志（成功 / 冲突 / 未找到 / 重复回放）
CREATE TABLE IF NOT EXISTS undo_attempts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_no    TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    detail_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_changes_order_field
    ON commit_changes(order_id, field_name);
CREATE INDEX IF NOT EXISTS idx_changes_commit_seq
    ON commit_changes(commit_seq);
"""

# 内置维修单。当前值 = 误提交 TX-000001 提交后的值；其“旧值”在 SEED_CHANGES 中。
SEED_ORDERS = [
    (1, "WX-2026-1001", "1号楼东区机房空调不制冷", "高", "三组", "处理中", "李伟",
     "机房温度持续偏高，空调外机运行异响，需尽快检修。",
     "2026-11-28 08:30:00", "2026-12-03 09:14:22"),
    (2, "WX-2026-1002", "3号客梯运行异响并偶发停机", "高", "三组", "待处理", "王芳",
     "乘客反映轿厢有金属摩擦声，本周曾两次短暂停机。",
     "2026-11-29 10:05:00", "2026-12-03 09:14:22"),
    (3, "WX-2026-1003", "消防控制室主机频繁误报", "紧急", "三组", "处理中", "张敏",
     "近三天火灾主机误报 7 次，需排查回路与烟感。",
     "2026-12-01 14:20:00", "2026-12-03 09:14:22"),
    (4, "WX-2026-1004", "地下二层车库排水泵不启动", "紧急", "三组", "待处理", "赵强",
     "排水泵手动/自动均不启动，暴雨天气存在积水倒灌风险。",
     "2026-12-02 09:40:00", "2026-12-03 09:14:22"),
    (5, "WX-2026-1005", "西门前台门禁读卡器无响应", "低", "二组", "待处理", "陈杰",
     "刷卡无反应，门磁与电锁正常，疑似读卡器故障。",
     "2026-12-01 15:02:00", "2026-12-01 15:02:00"),
    (6, "WX-2026-1006", "大会议室投影仪无信号", "中", "一组", "已完成", "刘洋",
     "HDMI 接口松动导致无信号，已更换线缆并复测正常。",
     "2026-11-30 16:10:00", "2026-12-02 17:40:00"),
]

# 误提交 TX-000001 实际写入的 8 个字段变更（4 张单 × 2 个字段）
SEED_CHANGES = [
    (1, "WX-2026-1001", "priority", "优先级", "中", "高"),
    (1, "WX-2026-1001", "handling_group", "处理组", "一组", "三组"),
    (2, "WX-2026-1002", "priority", "优先级", "低", "高"),
    (2, "WX-2026-1002", "handling_group", "处理组", "二组", "三组"),
    (3, "WX-2026-1003", "priority", "优先级", "中", "紧急"),
    (3, "WX-2026-1003", "handling_group", "处理组", "一组", "三组"),
    (4, "WX-2026-1004", "priority", "优先级", "高", "紧急"),
    (4, "WX-2026-1004", "handling_group", "处理组", "四组", "三组"),
]

SEED_BAD_COMMIT_NO = "TX-000001"
SEED_BAD_CREATED_AT = "2026-12-03 09:14:22"
SEED_BAD_NOTE = (
    "【误操作】数据库运维在一笔事务中批量调整维修单的「优先级」和「处理组」，"
    "本应只处理 2 张单，实际波及 WX-2026-1001~1004 共 4 张单、8 个字段。"
)


def init_db(db_path: str | Path) -> None:
    """建表并在空库时写入内置维修单与那笔误提交。幂等。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path), timeout=10) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA_SQL)
        n_commits = conn.execute("SELECT COUNT(*) AS n FROM commits").fetchone()["n"]
        if n_commits == 0:
            _seed(conn)
        conn.commit()


def _seed(conn: sqlite3.Connection) -> None:
    conn.executemany(
        """INSERT INTO repair_orders
           (id, order_no, title, priority, handling_group, status, assignee,
            description, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        SEED_ORDERS,
    )
    conn.execute(
        """INSERT INTO commits (seq, commit_no, kind, note, actor, created_at)
           VALUES (1, ?, 'seed-mistake', ?, 'ops-dba@prod', ?)""",
        (SEED_BAD_COMMIT_NO, SEED_BAD_NOTE, SEED_BAD_CREATED_AT),
    )
    conn.executemany(
        """INSERT INTO commit_changes
           (commit_seq, commit_no, order_id, order_no, field_name, field_label,
            old_value, new_value)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?)""",
        [(SEED_BAD_COMMIT_NO, *ch) for ch in SEED_CHANGES],
    )


@contextmanager
def db_conn(db_path: str | Path):
    """每个请求一个连接；正常退出提交，异常回滚，最终关闭。"""
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 领域服务：编辑 / 提交台账 / 撤销
# ---------------------------------------------------------------------------

def _normalize_field(key: str, raw: Any) -> str:
    spec = FIELD_SPECS[key]
    val = "" if raw is None else str(raw)
    val = val.strip()
    if spec["input"] == "select" and val not in spec["options"]:
        allowed = "、".join(spec["options"])
        raise EditError(f"字段「{spec['label']}」的取值“{val}”不合法，允许值：{allowed}")
    if len(val) > spec["maxlen"]:
        raise EditError(f"字段「{spec['label']}」长度不能超过 {spec['maxlen']} 个字符")
    return val


def _insert_commit(
    conn: sqlite3.Connection,
    *,
    kind: str,
    note: str,
    actor: str,
    changes: list[dict[str, Any]],
) -> str:
    """在当前事务内插入提交与字段镜像，返回提交号。调用方负责外层事务。"""
    next_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM commits").fetchone()["s"]
    commit_no = f"TX-{next_seq:06d}"
    conn.execute(
        "INSERT INTO commits (seq, commit_no, kind, note, actor, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (next_seq, commit_no, kind, note, actor, now_str()),
    )
    for ch in changes:
        conn.execute(
            """INSERT INTO commit_changes
               (commit_seq, commit_no, order_id, order_no, field_name, field_label,
                old_value, new_value)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                next_seq,
                commit_no,
                ch["order_id"],
                ch["order_no"],
                ch["field"],
                ch["field_label"],
                ch["old"],
                ch["new"],
            ),
        )
    return commit_no


def edit_order(
    conn: sqlite3.Connection,
    order_id: int,
    updates: dict[str, Any],
    *,
    note: str = "",
    actor: str = "web-single",
) -> dict[str, Any] | None:
    """单独更正一张单：只落实际变化字段，生成一笔 single-edit 提交。无变化返回 None。"""
    order = conn.execute("SELECT * FROM repair_orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise EditError(f"维修单不存在：id={order_id}")

    clean: dict[str, str] = {}
    for key, raw in updates.items():
        if key in FIELD_SPECS:
            clean[key] = _normalize_field(key, raw)

    changes: list[dict[str, Any]] = []
    for key, new_val in clean.items():
        column = FIELD_SPECS[key]["column"]  # 白名单列名
        old_val = str(order[column] if order[column] is not None else "")
        if old_val != new_val:
            changes.append(
                {
                    "order_id": order["id"],
                    "order_no": order["order_no"],
                    "field": key,
                    "field_label": FIELD_SPECS[key]["label"],
                    "old": old_val,
                    "new": new_val,
                }
            )

    if not changes:
        return None

    ts = now_str()
    for ch in changes:
        column = FIELD_SPECS[ch["field"]]["column"]
        conn.execute(
            f"UPDATE repair_orders SET {column} = ?, updated_at = ? WHERE id = ?",
            (ch["new"], ts, ch["order_id"]),
        )

    commit_no = _insert_commit(
        conn,
        kind="single-edit",
        note=note.strip() or f"单独更正维修单 {order['order_no']}",
        actor=actor,
        changes=changes,
    )
    return {"commit_no": commit_no, "changes": changes}


def prepare_batch_inputs(
    order_ids: list[Any],
    updates: dict[str, Any],
) -> tuple[list[int], dict[str, str]]:
    """
    批改的“整理清单”阶段：纯 Python 计算，不触碰数据库写事务。

    - 白名单校验并规范化「优先级 / 处理组」新值（非法枚举直接抛 EditError）；
    - 解析全部勾选 id，去重且**保持首次出现的勾选顺序**，非法 id 抛 EditError。

    这一阶段不获取任何写锁，因此期间其他请求的单张更正（edit_order）可以照常入库。
    """
    clean_updates: dict[str, str] = {}
    for key, raw in (updates or {}).items():
        if key in BATCH_FIELDS and raw is not None and str(raw).strip() != "":
            clean_updates[key] = _normalize_field(key, raw)
    if not clean_updates:
        raise EditError("请至少选择一个要批改的字段（优先级或处理组），“不修改”的字段不会提交。")

    if not order_ids:
        raise EditError("请至少勾选一张维修单。")

    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in order_ids:
        try:
            oid = int(raw_id)
        except (TypeError, ValueError):
            raise EditError(f"非法的维修单 id：{raw_id!r}")
        if oid not in seen:  # 重复单号只处理一次，并保留第一次出现时的勾选顺序
            seen.add(oid)
            unique_ids.append(oid)
    return unique_ids, clean_updates


def _insert_commit_bulk(
    conn: sqlite3.Connection,
    *,
    kind: str,
    note: str,
    actor: str,
    changes: list[dict[str, Any]],
) -> str:
    """在当前事务内插入提交与字段镜像（镜像用 executemany 批量写），返回提交号。"""
    next_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM commits").fetchone()["s"]
    commit_no = f"TX-{next_seq:06d}"
    conn.execute(
        "INSERT INTO commits (seq, commit_no, kind, note, actor, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (next_seq, commit_no, kind, note, actor, now_str()),
    )
    if changes:
        conn.executemany(
            """INSERT INTO commit_changes
               (commit_seq, commit_no, order_id, order_no, field_name, field_label,
                old_value, new_value)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    next_seq,
                    commit_no,
                    ch["order_id"],
                    ch["order_no"],
                    ch["field"],
                    ch["field_label"],
                    ch["old"],
                    ch["new"],
                )
                for ch in changes
            ],
        )
    return commit_no


def batch_edit(
    order_ids: list[Any],
    updates: dict[str, Any],
    db_path: str | Path,
    *,
    note: str = "",
    actor: str = "web-batch",
) -> dict[str, Any]:
    """
    大批量批改优先级/处理组（集合式 SQL，整笔一个事务、一个提交号）。

    与逐单查询/逐字段写库的旧实现不同，这里：
      1. 先在 Python 内完成清单整理（prepare_batch_inputs），不持有写锁，单张更正可交错入库；
      2. 打开独立连接并以 BEGIN IMMEDIATE **第一时间取得写权限**，随后所有库值快照与字段
         前后镜像都基于“取得写权限之后”的库值生成——准备期间完成的任何单张更正都会被读到；
      3. 用临时表 + 单条集合式 UPDATE 完成批改，不存在的单 / 台账写入失败均抛错，触发整笔回滚；
      4. 重复单号只处理一次；保留勾选顺序、原回执字段（commits/commit_changes 结构不变）和
         “无变化不产生提交号”的处理规则；
      5. 返回 sql_count：本笔事务实际执行的 SQL 条数（含临时表操作与 BEGIN/COMMIT，
         不含随后的页面查询），供自测核对 BATCH_SQL_BUDGET 预算。
    """
    # ---- 阶段 1：整理清单（纯 Python，无写锁；期间单张更正可照常入库）----
    unique_ids, clean_updates = prepare_batch_inputs(order_ids, updates)

    # ---- 阶段 2：独立连接 + 显式事务，取得写权限后再读库值 ----
    raw = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys=ON")
    raw.execute("PRAGMA busy_timeout=10000")

    # 统计“逻辑 SQL 语句”条数：每次 execute / executemany 各算 1 条
    # （executemany 内部按行展开，trace 回调会按行计数，不能用它衡量语句数）。
    # C 级连接的方法只读，无法 monkeypatch，因此用轻量代理包装。
    class _CountingConn:
        def __init__(self, inner: sqlite3.Connection):
            self._inner = inner
            self.sql_count = 0

        def execute(self, sql: str, params: Any = ()):
            self.sql_count += 1
            return self._inner.execute(sql, params)

        def executemany(self, sql: str, seq: Any):
            self.sql_count += 1
            return self._inner.executemany(sql, seq)

        def close(self):
            self._inner.close()

    conn = _CountingConn(raw)
    sql_count = 0
    try:
        # isolation_level=None 进入 autocommit 模式，由我们手动控制事务，
        # 让 BEGIN IMMEDIATE 立即获取 RESERVED 写锁（兼容 Python 3.11/3.12）。
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 2.1 勾选 id 写入会话级临时表（按绑定参数上限分块；2000 个 id 仅 3 条 INSERT）
            conn.execute(
                "CREATE TEMP TABLE tmp_batch_pick "
                "(row_no INTEGER PRIMARY KEY, order_id INTEGER NOT NULL)"
            )
            for start in range(0, len(unique_ids), BATCH_ID_CHUNK):
                chunk = unique_ids[start:start + BATCH_ID_CHUNK]
                conn.executemany(
                    "INSERT INTO tmp_batch_pick(row_no, order_id) VALUES (?, ?)",
                    [(start + idx + 1, oid) for idx, oid in enumerate(chunk)],
                )

            # 2.2 不存在的单：一条集合查询判定，命中即整笔报错回滚
            missing = conn.execute(
                """SELECT p.order_id AS order_id
                   FROM tmp_batch_pick p
                   LEFT JOIN repair_orders o ON o.id = p.order_id
                   WHERE o.id IS NULL
                   ORDER BY p.row_no"""
            ).fetchall()
            if missing:
                raise EditError(
                    f"维修单不存在：id={missing[0]['order_id']}"
                    f"（共 {len(missing)} 张不存在），整笔回滚"
                )

            # 2.3 在取得写权限后的库值上做快照（row_no 保证与勾选顺序一致），
            #     字段前后镜像完全由该快照生成，准备期间交错入库的单张更正不会被覆盖。
            snapshot = conn.execute(
                """SELECT p.row_no AS row_no, o.id AS order_id, o.order_no AS order_no,
                          o.priority AS priority, o.handling_group AS handling_group
                   FROM tmp_batch_pick p
                   JOIN repair_orders o ON o.id = p.order_id
                   ORDER BY p.row_no"""
            ).fetchall()

            all_changes: list[dict[str, Any]] = []
            touched_order_nos: list[str] = []
            seen_touched: set[int] = set()
            for row in snapshot:
                row_changes: list[dict[str, Any]] = []
                for key, new_val in clean_updates.items():
                    column = FIELD_SPECS[key]["column"]  # 白名单列名
                    old_val = str(row[column] if row[column] is not None else "")
                    if old_val != new_val:  # 无变化字段规则不变：不入镜像、不产生 UPDATE 差异
                        row_changes.append(
                            {
                                "order_id": row["order_id"],
                                "order_no": row["order_no"],
                                "field": key,
                                "field_label": FIELD_SPECS[key]["label"],
                                "old": old_val,
                                "new": new_val,
                            }
                        )
                if row_changes:
                    if row["order_id"] not in seen_touched:
                        seen_touched.add(row["order_id"])
                        touched_order_nos.append(row["order_no"])
                    all_changes.extend(row_changes)

            if not all_changes:
                # 与旧规则一致：全部相同则拒绝生成提交号，事务回滚，不留任何痕迹
                raise EditError("所选新值与当前值全部相同，没有实际变更，未生成提交号。")

            ts = now_str()

            # 2.4 集合式批改：每个被批改字段仅一条 UPDATE，只命中“新值与当前值不同”的行
            #     （与镜像口径一致），代替旧实现逐单逐字段的上千条 UPDATE。
            for key, new_val in clean_updates.items():
                column = FIELD_SPECS[key]["column"]
                conn.execute(
                    f"""UPDATE repair_orders
                        SET {column} = ?, updated_at = ?
                        WHERE id IN (
                            SELECT p.order_id FROM tmp_batch_pick p
                            JOIN repair_orders o ON o.id = p.order_id
                            WHERE COALESCE(o.{column}, '') <> ?
                        )""",
                    (new_val, ts, new_val),
                )

            # 2.5 台账写入（commits + commit_changes），结构/回执字段与旧实现完全一致；
            #     任何写入失败都会抛异常并在下方 ROLLBACK，整笔回滚。
            commit_no = _insert_commit_bulk(
                conn,
                kind="batch-edit",
                note=note.strip() or f"批量批改 {len(touched_order_nos)} 张维修单的优先级/处理组",
                actor=actor,
                changes=all_changes,
            )

            # 2.6 提交前做 SQL 预算防御性自检：超预算则抛错走 ROLLBACK，绝不带着超标语句提交。
            #     此时计数比最终值少最后一条 COMMIT（+1 后比较，口径与回执一致）。
            if conn.sql_count + 1 > BATCH_SQL_BUDGET:
                raise EditError(
                    f"本笔批改已执行 SQL {conn.sql_count + 1} 条，超过预算 {BATCH_SQL_BUDGET} 条，整笔回滚。"
                )
            conn.execute("COMMIT")
        except Exception:
            # 任何校验失败（不存在单/无变化/超预算）或台账/更新写入失败都在此整笔回滚。
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass  # 连接已处于异常态时，关闭连接也会自动回滚，避免掩盖原始异常
            raise
        finally:
            # 事务结束即记下本笔事务的逻辑 SQL 条数（含 BEGIN/COMMIT 或 ROLLBACK、临时表操作）
            sql_count = conn.sql_count
    finally:
        # 临时表为连接级对象，连接关闭即自动销毁；这里显式 DROP 一次且放在事务外，
        # 因此不计入“批改事务”的 SQL 预算。
        try:
            raw.execute("DROP TABLE IF EXISTS temp.tmp_batch_pick")
        except sqlite3.Error:
            pass
        conn.close()

    return {
        "commit_no": commit_no,
        "changes": all_changes,
        "order_count": len(touched_order_nos),
        "order_nos": touched_order_nos,
        "selected_count": len(unique_ids),
        "selected_order_nos": [r["order_no"] for r in snapshot],
        "unchanged_count": len(unique_ids) - len(touched_order_nos),
        "field_change_count": len(all_changes),
        "sql_count": sql_count,
        "sql_budget": BATCH_SQL_BUDGET,
    }


def _log_attempt(
    conn: sqlite3.Connection, commit_no: str, outcome: str, result: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO undo_attempts (commit_no, outcome, detail_json, created_at) "
        "VALUES (?, ?, ?, ?)",
        (commit_no, outcome, json.dumps(result, ensure_ascii=False), now_str()),
    )


def _find_conflicts(
    conn: sqlite3.Connection,
    commit: sqlite3.Row,
    changes: list[sqlite3.Row],
) -> list[dict[str, Any]]:
    """
    对目标提交的每个待还原 (单, 字段)，查找“提交序号更大”的后续字段变更。
    只要存在任意一条后续镜像（无论后来的值是否又改回），即构成冲突。
    """
    conflicts: list[dict[str, Any]] = []
    for ch in changes:
        later = conn.execute(
            """
            SELECT c.commit_no AS later_commit_no, c.kind AS later_kind,
                   c.note AS later_note, c.created_at AS later_created_at,
                   cc.old_value AS later_old, cc.new_value AS later_new
            FROM commit_changes cc
            JOIN commits c ON c.seq = cc.commit_seq
            WHERE cc.order_id = ? AND cc.field_name = ? AND c.seq > ?
            ORDER BY c.seq, cc.id
            """,
            (ch["order_id"], ch["field_name"], commit["seq"]),
        ).fetchall()
        if not later:
            continue

        order = conn.execute(
            "SELECT order_no, title, priority, handling_group FROM repair_orders WHERE id = ?",
            (ch["order_id"],),
        ).fetchone()
        column = FIELD_SPECS[ch["field_name"]]["column"]
        conflicts.append(
            {
                "order_id": ch["order_id"],
                "order_no": ch["order_no"],
                "title": order["title"] if order else "",
                "field": ch["field_name"],
                "field_label": ch["field_label"],
                "restore_to": ch["old_value"],          # 撤销将还原成的值
                "committed_value": ch["new_value"],    # 目标提交写入的值
                "current_value": order[column] if order else None,
                "later_modifications": [dict(r) for r in later],
            }
        )
    return conflicts


def undo_by_commit(conn: sqlite3.Connection, commit_no: str | None) -> dict[str, Any]:
    """
    凭提交号撤销。返回结果字典：
      outcome = success   （可能 idempotent_replay=True，表示重复撤销回放首次结果）
      outcome = conflict  （整笔未执行，conflicts 列出全部冲突）
      outcome = not_found
    所有读写在调用方提供的同一连接/事务内完成。
    """
    commit_no = (commit_no or "").strip()
    ts = now_str()

    commit = conn.execute(
        "SELECT * FROM commits WHERE commit_no = ?", (commit_no,)
    ).fetchone()
    if commit is None:
        result = {
            "outcome": "not_found",
            "commit_no": commit_no,
            "message": f"找不到提交号“{commit_no}”，请核对提交号后重试。",
            "conflicts": [],
            "restored": [],
            "idempotent_replay": False,
        }
        _log_attempt(conn, commit_no, "not_found", result)
        return result

    # 幂等：已成功撤销过的提交，直接回放首次结果，不再执行任何还原
    existing = conn.execute(
        "SELECT result_json, created_at FROM undo_records WHERE commit_no = ?",
        (commit_no,),
    ).fetchone()
    if existing is not None:
        stored = json.loads(existing["result_json"])
        stored["idempotent_replay"] = True
        stored["first_undone_at"] = existing["created_at"]
        stored["replayed_at"] = ts
        _log_attempt(conn, commit_no, "already_undone", stored)
        return stored

    changes = conn.execute(
        "SELECT * FROM commit_changes WHERE commit_seq = ? ORDER BY id",
        (commit["seq"],),
    ).fetchall()

    conflicts = _find_conflicts(conn, commit, changes)
    if conflicts:
        # 冲突：整笔拒绝，不做任何 UPDATE；仅记录审计
        result = {
            "outcome": "conflict",
            "commit_no": commit_no,
            "kind": commit["kind"],
            "commit_note": commit["note"],
            "created_at": commit["created_at"],
            "message": (
                f"撤销被拒绝：提交 {commit_no} 中有 {len(conflicts)} 个待还原字段"
                "在该提交之后又被修改过（即使值已改回也视为冲突）。为保证数据安全，"
                "整笔撤销未执行任何字段还原，请先处理下列冲突后再试。"
            ),
            "conflicts": conflicts,
            "restored": [],
            "idempotent_replay": False,
        }
        _log_attempt(conn, commit_no, "conflict", result)
        return result

    # 无冲突：按字段镜像逐字段还原（只动本提交实际改过的列）
    restored: list[dict[str, Any]] = []
    for ch in changes:
        column = FIELD_SPECS[ch["field_name"]]["column"]
        conn.execute(
            f"UPDATE repair_orders SET {column} = ?, updated_at = ? WHERE id = ?",
            (ch["old_value"], ts, ch["order_id"]),
        )
        restored.append(
            {
                "order_id": ch["order_id"],
                "order_no": ch["order_no"],
                "field": ch["field_name"],
                "field_label": ch["field_label"],
                "restored_value": ch["old_value"],
                "value_before_commit": ch["old_value"],
                "value_after_commit": ch["new_value"],
            }
        )

    result = {
        "outcome": "success",
        "commit_no": commit_no,
        "kind": commit["kind"],
        "commit_note": commit["note"],
        "created_at": commit["created_at"],
        "undone_at": ts,
        "restored_count": len(restored),
        "orders_touched": sorted({r["order_no"] for r in restored}),
        "restored": restored,
        "preserved_note": "仅还原该事务实际改变的字段与旧值；其他字段（如状态、经办人等）的后续编辑均保持不变。",
        "idempotent_replay": False,
    }
    conn.execute(
        "INSERT INTO undo_records (commit_no, status, result_json, created_at) "
        "VALUES (?, 'undone', ?, ?)",
        (commit_no, json.dumps(result, ensure_ascii=False), ts),
    )
    _log_attempt(conn, commit_no, "success", result)
    return result


# ---------------------------------------------------------------------------
# 台账读取（页面 / API 共用）
# ---------------------------------------------------------------------------

def fetch_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM repair_orders ORDER BY id")]


def fetch_ledger(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    commits = [
        dict(r)
        for r in conn.execute(
            """
            SELECT c.seq, c.commit_no, c.kind, c.note, c.actor, c.created_at,
                   (SELECT COUNT(*) FROM commit_changes cc WHERE cc.commit_seq = c.seq) AS change_count,
                   u.created_at AS undone_at
            FROM commits c
            LEFT JOIN undo_records u ON u.commit_no = c.commit_no
            ORDER BY c.seq DESC
            """
        )
    ]
    changes_by: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute("SELECT * FROM commit_changes ORDER BY id"):
        ch = dict(row)
        changes_by.setdefault(ch["commit_no"], []).append(ch)
    return commits, changes_by


# ---------------------------------------------------------------------------
# Flask 应用
# ---------------------------------------------------------------------------

def create_app(db_path: str | Path | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = str(
        db_path or os.environ.get("REPAIR_DB_PATH") or DEFAULT_DB_PATH
    )
    app.config["SECRET_KEY"] = os.environ.get(
        "SECRET_KEY", "dev-insecure-secret-key-repair-undo"
    )
    # Flask 3：让 JSON 接口直接返回 UTF-8 中文，便于 curl 核对
    app.json.ensure_ascii = False

    init_db(app.config["DB_PATH"])

    @app.context_processor
    def inject_globals():
        return {"FIELD_SPECS": FIELD_SPECS, "BATCH_FIELDS": BATCH_FIELDS, "KIND_LABELS": KIND_LABELS}

    # ---------------- 页面 ----------------

    @app.get("/")
    def index():
        with db_conn(app.config["DB_PATH"]) as conn:
            orders = fetch_orders(conn)
            commits, changes_by = fetch_ledger(conn)
            seed_bad = next(
                (c for c in commits if c["kind"] == "seed-mistake" and not c["undone_at"]),
                None,
            )
        return render_template(
            "index.html",
            orders=orders,
            commits=commits,
            changes_by=changes_by,
            seed_bad=seed_bad,
            undo_result=None,
        )

    @app.get("/orders/<int:order_id>/edit")
    def order_edit_form(order_id: int):
        with db_conn(app.config["DB_PATH"]) as conn:
            order = conn.execute(
                "SELECT * FROM repair_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                abort(404)
            order_d = dict(order)
        return render_template(
            "order_edit.html", order=order_d, form=order_d, error=None
        )

    @app.post("/orders/<int:order_id>/edit")
    def order_edit_submit(order_id: int):
        updates = {key: request.form.get(key, "") for key in FIELD_SPECS}
        try:
            with db_conn(app.config["DB_PATH"]) as conn:
                outcome = edit_order(
                    conn,
                    order_id,
                    updates,
                    note=request.form.get("note", ""),
                    actor="web-single",
                )
        except EditError as exc:
            with db_conn(app.config["DB_PATH"]) as conn:
                order = conn.execute(
                    "SELECT * FROM repair_orders WHERE id = ?", (order_id,)
                ).fetchone()
                if order is None:
                    abort(404)
                order_d = dict(order)
            return (
                render_template(
                    "order_edit.html",
                    order=order_d,
                    form=updates,
                    error=str(exc),
                ),
                400,
            )

        if outcome is None:
            flash("没有检测到字段变化，未生成新的提交号。", "info")
            return redirect(url_for("order_edit_form", order_id=order_id))

        flash(
            f"已单独更正维修单 {outcome['changes'][0]['order_no']}，"
            f"生成提交号 {outcome['commit_no']}（{len(outcome['changes'])} 个字段变更）。"
            "可在“提交台账”中凭该号撤销。",
            "success",
        )
        return redirect(url_for("index") + "#commits")

    @app.post("/batch-edit")
    def batch_edit_view():
        order_ids = request.form.getlist("order_ids")
        updates = {key: request.form.get(key, "") for key in BATCH_FIELDS}
        try:
            outcome = batch_edit(
                order_ids,
                updates,
                app.config["DB_PATH"],
                note=request.form.get("note", ""),
                actor="web-batch",
            )
        except EditError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index") + "#batch")

        flash(
            f"批量批改已提交，提交号 {outcome['commit_no']}：本次勾选 {outcome['selected_count']} 张"
            f"（去重后），实际变更 {outcome['order_count']} 张、{outcome['field_change_count']} 个字段，"
            f"无变化 {outcome['unchanged_count']} 张；整笔事务执行 SQL {outcome['sql_count']} 条"
            f"（预算 {outcome['sql_budget']} 条，含临时表与事务语句）。",
            "success",
        )
        return redirect(url_for("index") + "#commits")

    @app.post("/undo")
    def undo_view():
        commit_no = request.form.get("commit_no", "")
        with db_conn(app.config["DB_PATH"]) as conn:
            result = undo_by_commit(conn, commit_no)
            orders = fetch_orders(conn)
            commits, changes_by = fetch_ledger(conn)
            seed_bad = next(
                (c for c in commits if c["kind"] == "seed-mistake" and not c["undone_at"]),
                None,
            )
        return render_template(
            "index.html",
            orders=orders,
            commits=commits,
            changes_by=changes_by,
            seed_bad=seed_bad,
            undo_result=result,
        )

    # ---------------- JSON API（便于自动化核对 / curl） ----------------

    @app.get("/api/health")
    def api_health():
        return jsonify(
            {
                "status": "ok",
                "db_path": app.config["DB_PATH"],
                "seed_bad_commit": SEED_BAD_COMMIT_NO,
            }
        )

    @app.get("/api/orders")
    def api_orders():
        with db_conn(app.config["DB_PATH"]) as conn:
            return jsonify({"orders": fetch_orders(conn)})

    @app.get("/api/commits")
    def api_commits():
        with db_conn(app.config["DB_PATH"]) as conn:
            commits, changes_by = fetch_ledger(conn)
        return jsonify({"commits": commits, "changes_by_commit": changes_by})

    @app.post("/api/batch-edit")
    def api_batch_edit():
        data = request.get_json(silent=True) or request.form
        try:
            outcome = batch_edit(
                data.get("order_ids") or [],
                {k: data.get(k) for k in BATCH_FIELDS},
                app.config["DB_PATH"],
                note=data.get("note", "") or "",
                actor="api-batch",
            )
        except EditError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(outcome), 201

    @app.post("/api/orders/<int:order_id>/edit")
    def api_order_edit(order_id: int):
        data = request.get_json(silent=True) or request.form
        updates = {k: data.get(k) for k in FIELD_SPECS if k in data}
        try:
            with db_conn(app.config["DB_PATH"]) as conn:
                outcome = edit_order(
                    conn,
                    order_id,
                    updates,
                    note=data.get("note", "") or "",
                    actor="api-single",
                )
        except EditError as exc:
            return jsonify({"error": str(exc)}), 400
        if outcome is None:
            return jsonify({"error": "没有检测到字段变化，未生成提交号。"}), 400
        return jsonify(outcome), 201

    @app.post("/api/undo")
    def api_undo():
        data = request.get_json(silent=True) or request.form
        commit_no = data.get("commit_no") if hasattr(data, "get") else None
        with db_conn(app.config["DB_PATH"]) as conn:
            result = undo_by_commit(conn, commit_no or "")
        status_code = {
            "success": 200,
            "conflict": 409,
            "not_found": 404,
        }.get(result["outcome"], 200)
        return jsonify(result), status_code

    return app


# 供 `flask --app app run` / gunicorn 使用
app = create_app()


def main() -> None:
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
