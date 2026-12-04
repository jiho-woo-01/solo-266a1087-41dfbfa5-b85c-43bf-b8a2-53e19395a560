#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
大批量批改专项自测（Flask test client + 临时 SQLite，不占端口）。

运行：
    python3 scripts/selftest_batch.py

覆盖本次优化的全部硬性要求：
  1. 大批量：2000 张不同单、优先级与处理组同时改，整笔事务 SQL 条数 < 200
     （含临时表操作与 BEGIN/COMMIT，不含随后的页面查询），且单条 SQL 绑定参数 <= 999；
  2. 交错更正：服务端“整理清单”期间单张更正照常入库，且批改按取得写权限后的库值
     生成字段前后镜像（准备期间的更正被正确读到、不被覆盖）；
  3. 重复单号只处理一次、保留勾选顺序、保留无变化处理规则与原回执字段；
  4. 回滚：不存在的单、台账写入失败均整笔回滚，库值与台账一行不动；
  5. 原凭号撤销（TX-xxxxxx）与冲突判定在大批量提交上照常工作；
  6. 网页（HTML 表单）路径与计数展示。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="repair-batch-selftest-"))
os.environ["REPAIR_DB_PATH"] = str(TMP / "import-default.db")

import app as repair_app  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0
DEMO_COUNT = 2000


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{label} {detail}")


def connect(db_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(db_path), timeout=10)
    c.row_factory = sqlite3.Row
    return c


def seed_demo_orders(db_path: Path, count: int) -> list[int]:
    """直接写库插入 count 张样例单，返回新单 id 列表（不触碰 commits 台账）。"""
    prios = ["低", "中", "高", "紧急"]
    groups = ["一组", "二组", "三组", "四组", "未分配"]
    with connect(db_path) as c:
        max_id = c.execute("SELECT MAX(id) FROM repair_orders").fetchone()[0]
        # 同一库多次播种时，序号在已有 WX-DEMO- 单据之后继续，避免单号唯一约束冲突
        existing_demo = c.execute(
            "SELECT COUNT(*) FROM repair_orders WHERE order_no LIKE 'WX-DEMO-%'").fetchone()[0]
        rows = []
        ids = []
        for i in range(count):
            seq = existing_demo + i + 1
            oid = max_id + 1 + i
            ids.append(oid)
            rows.append(
                (
                    oid, f"WX-DEMO-{seq:06d}", f"夜间样例单{seq:06d}",
                    prios[i % 4], groups[i % 5], "待处理", "",
                    "大批量自测临时样例", "2026-12-04 02:00:00", "2026-12-04 02:00:00",
                )
            )
        c.executemany(
            """INSERT INTO repair_orders
               (id, order_no, title, priority, handling_group, status, assignee,
                description, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        c.commit()
    return ids


def scenario_large_batch(root: Path) -> Path:
    print("\n=== 场景 1：2000 张不同单、双字段批改，SQL < 200、参数 <= 999 ===")
    db_path = root / "large.db"
    client = repair_app.create_app(db_path).test_client()
    demo_ids = seed_demo_orders(db_path, DEMO_COUNT)
    check(len(demo_ids) == DEMO_COUNT, f"播种 {DEMO_COUNT} 张样例单", f"got {len(demo_ids)}")

    # 打乱顺序 + 混入重复单号，验证去重与顺序保留
    shuffled = list(reversed(demo_ids))
    payload_ids = [shuffled[0]] + shuffled + [shuffled[0], shuffled[1], shuffled[0]]
    resp = client.post("/api/batch-edit", json={
        "order_ids": payload_ids,
        "priority": "紧急",
        "handling_group": "一组",
        "note": "夜间统一调整",
    })
    body = resp.get_json()
    check(resp.status_code == 201, "大批量批改返回 201", f"{resp.status_code} {body if resp.status_code != 201 else ''}")
    check(body["selected_count"] == DEMO_COUNT, "重复单号只处理一次（去重后 2000）",
          str(body.get("selected_count")))
    check(body["sql_count"] < 200, "整笔事务 SQL 条数 < 200（含临时表与事务语句）",
          f"sql_count={body.get('sql_count')}")
    check(body["sql_count"] <= 15, "2000 单实际仅十余条 SQL（集合式 + 临时表）",
          f"sql_count={body.get('sql_count')}")
    check(body["sql_budget"] == 200, "回执给出 SQL 预算 200")

    # 绑定参数上限：临时表分块大小不超过 999，任何单条语句参数不超限
    check(repair_app.BATCH_ID_CHUNK <= 999, "临时表写入分块 <= 999 参数",
          str(repair_app.BATCH_ID_CHUNK))

    # 选单顺序保留：回执 selected_order_nos 与去重后的勾选顺序一致
    with connect(db_path) as c:
        id_to_no = {r["id"]: r["order_no"] for r in c.execute("SELECT id, order_no FROM repair_orders")}
    expected_order = [id_to_no[i] for i in shuffled]  # 去重后应等于 shuffled 本身
    check(body["selected_order_nos"] == expected_order, "回执保留去重后的勾选顺序")

    # 实际落库：被选中的单全部为 紧急/一组
    with connect(db_path) as c:
        placeholders = ",".join("?" * 900)  # 分批查，避免自测本身超参
        ok = True
        for s in range(0, len(demo_ids), 900):
            chunk = demo_ids[s:s + 900]
            ph = ",".join("?" * len(chunk))
            n = c.execute(
                f"SELECT COUNT(*) c FROM repair_orders WHERE id IN ({ph}) "
                "AND priority='紧急' AND handling_group='一组'", chunk,
            ).fetchone()["c"]
            ok = ok and (n == len(chunk))
    check(ok, "2000 张单的优先级/处理组全部落库为 紧急/一组")

    # 台账：commit_changes 行数 == 回执 field_change_count，且只含实际变化字段
    commit_no = body["commit_no"]
    with connect(db_path) as c:
        cc = c.execute(
            "SELECT COUNT(*) c FROM commit_changes WHERE commit_no=?", (commit_no,)
        ).fetchone()["c"]
        kinds = [r["kind"] for r in c.execute("SELECT kind FROM commits WHERE commit_no=?", (commit_no,))]
        fields = {r["field_name"] for r in c.execute(
            "SELECT DISTINCT field_name field_name FROM commit_changes WHERE commit_no=?", (commit_no,))}
    check(cc == body["field_change_count"], "台账镜像行数与回执 field_change_count 一致",
          f"{cc} vs {body.get('field_change_count')}")
    check(kinds == ["batch-edit"], "提交台账 kind=batch-edit，回执结构保留", str(kinds))
    check(fields == {"priority", "handling_group"}, "镜像只涉及优先级/处理组两个字段", str(fields))
    check(body["order_count"] <= DEMO_COUNT and body["order_count"] + body["unchanged_count"] == DEMO_COUNT,
          "实际变更张数 + 无变化张数 = 去勾选张数",
          f"{body.get('order_count')}+{body.get('unchanged_count')}")
    return db_path


def scenario_interleave(root: Path) -> Path:
    print("\n=== 场景 2：整理清单期间单张更正照常入库 + 镜像基于写锁后库值 ===")
    db_path = root / "interleave.db"
    client = repair_app.create_app(db_path).test_client()
    demo_ids = seed_demo_orders(db_path, 50)

    # 在 batch_edit 的“清单整理完成、取得写锁之后、读快照之前”插入一次单张更正，
    # 用独立连接提交，模拟准备期间/获锁瞬间交错入库的更正。
    target_id = demo_ids[10]
    interleave_done = {"flag": False}
    orig_prepare = repair_app.prepare_batch_inputs

    def patched_prepare(order_ids, updates):
        # 阶段1（整理清单）本身不持锁；这里在整理期间就用独立连接做一次单张更正，
        # 验证“服务端整理批改单号清单期间，单张更正可照常入库”。
        with repair_app.db_conn(db_path) as c2:
            repair_app.edit_order(c2, target_id, {"priority": "低", "handling_group": "二组"},
                                  note="交错：整理清单期间的单张更正", actor="interleave")
        interleave_done["flag"] = True
        return orig_prepare(order_ids, updates)

    repair_app.prepare_batch_inputs = patched_prepare
    try:
        resp = client.post("/api/batch-edit", json={
            "order_ids": demo_ids, "priority": "紧急", "handling_group": "一组",
        })
    finally:
        repair_app.prepare_batch_inputs = orig_prepare

    body = resp.get_json()
    check(resp.status_code == 201, "交错场景批改仍成功 201", str(resp.status_code))
    check(interleave_done["flag"], "整理清单阶段确实交错执行了一次单张更正")

    # 交错的单张更正在批改事务开始前已提交：批改镜像的旧值必须是更正后的值（低/二组），
    # 而不是播种时的旧值；最终该单被批改覆盖为 紧急/一组，且单张更正生成了独立提交号。
    with connect(db_path) as c:
        mirror = [dict(r) for r in c.execute(
            "SELECT field_name, old_value, new_value FROM commit_changes "
            "WHERE commit_no=? AND order_id=? ORDER BY field_name",
            (body["commit_no"], target_id))]
        cur = c.execute("SELECT priority, handling_group FROM repair_orders WHERE id=?",
                        (target_id,)).fetchone()
        single_commits = c.execute(
            "SELECT COUNT(*) c FROM commits WHERE kind='single-edit'").fetchone()["c"]
    old_map = {m["field_name"]: m["old_value"] for m in mirror}
    check(old_map.get("priority") == "低" and old_map.get("handling_group") == "二组",
          "批改镜像旧值取自写锁后库值（读到交错更正后的 低/二组）", str(old_map))
    check(dict(cur)["priority"] == "紧急" and dict(cur)["handling_group"] == "一组",
          "交错单最终被批改覆盖为目标新值 紧急/一组", str(dict(cur)))
    check(single_commits == 1, "交错的单张更正独立生成了一笔 single-edit 提交", str(single_commits))
    return db_path


def scenario_dedup_order_and_nochange(root: Path) -> None:
    print("\n=== 场景 3：去重 / 勾选顺序 / 无变化规则 / 回执字段保留 ===")
    db_path = root / "dedup.db"
    client = repair_app.create_app(db_path).test_client()
    demo_ids = seed_demo_orders(db_path, 30)

    # 仅改优先级，且其中一张单当前优先级就等于目标值（取模可命中），验证无变化字段不入镜像
    pick = [demo_ids[0], demo_ids[1], demo_ids[0], demo_ids[2], demo_ids[1]]
    with connect(db_path) as c:
        no_map = {r["id"]: r["order_no"] for r in c.execute("SELECT id, order_no FROM repair_orders")}
        cur_prio = {r["id"]: r["priority"] for r in c.execute("SELECT id, priority FROM repair_orders")}
    resp = client.post("/api/batch-edit", json={"order_ids": pick, "priority": "高"})
    body = resp.get_json()
    check(resp.status_code == 201, "部分无变化的批改仍成功", str(resp.status_code))
    check(body["selected_count"] == 3, "去重后 3 张", str(body.get("selected_count")))
    check(body["selected_order_nos"] == [no_map[demo_ids[0]], no_map[demo_ids[1]], no_map[demo_ids[2]]],
          "回执顺序为首次出现顺序（去重保序）")
    # 无变化字段：当前已是 高 的单不应出现 priority 镜像
    with connect(db_path) as c:
        changed_ids = {r["order_id"] for r in c.execute(
            "SELECT DISTINCT order_id order_id FROM commit_changes WHERE commit_no=? AND field_name='priority'",
            (body["commit_no"],))}
    expect_changed = {i for i in [demo_ids[0], demo_ids[1], demo_ids[2]] if cur_prio[i] != "高"}
    check(changed_ids == expect_changed, "仅当前值不同的单产生 priority 镜像（无变化规则保留）",
          f"{sorted(changed_ids)} vs {sorted(expect_changed)}")
    check(body["field_change_count"] == len(expect_changed), "回执字段变更数与实际镜像一致")

    # 全部相同 -> 400 且不产生提交
    before_n = connect(db_path).execute("SELECT COUNT(*) c FROM commits").fetchone()["c"]
    r = client.post("/api/batch-edit", json={"order_ids": [demo_ids[0]], "priority": "高"})
    after_n = connect(db_path).execute("SELECT COUNT(*) c FROM commits").fetchone()["c"]
    check(r.status_code == 400 and "没有实际变更" in r.get_json()["error"], "全相同值 -> 400")
    check(before_n == after_n, "全相同值不产生提交号/台账行")

    # 非法枚举 / 非法 id
    check(client.post("/api/batch-edit", json={"order_ids": [1], "priority": "外星级别"}).status_code == 400,
          "非法枚举 -> 400")
    check(client.post("/api/batch-edit", json={"order_ids": ["abc"], "priority": "高"}).status_code == 400,
          "非法 id -> 400")
    check(client.post("/api/batch-edit", json={"order_ids": [], "priority": "高"}).status_code == 400,
          "空选单 -> 400")


def scenario_rollback(root: Path) -> None:
    print("\n=== 场景 4：不存在的单 / 台账写入失败 -> 整笔回滚 ===")
    db_path = root / "rollback.db"
    client = repair_app.create_app(db_path).test_client()
    demo_ids = seed_demo_orders(db_path, 40)

    def snapshot():
        with connect(db_path) as c:
            orders = [tuple(r) for r in c.execute(
                "SELECT id,priority,handling_group,updated_at FROM repair_orders ORDER BY id")]
            n_commits = c.execute("SELECT COUNT(*) c FROM commits").fetchone()["c"]
            n_changes = c.execute("SELECT COUNT(*) c FROM commit_changes").fetchone()["c"]
        return orders, n_commits, n_changes

    before = snapshot()
    r = client.post("/api/batch-edit", json={
        "order_ids": demo_ids[:10] + [999999, 888888], "priority": "紧急", "handling_group": "二组"})
    check(r.status_code == 400 and "不存在" in r.get_json()["error"], "含不存在单 -> 400 报错",
          str(r.get_json()))
    check(snapshot() == before, "不存在单触发整笔回滚，库值与台账完全不变")

    # 模拟台账写入失败（在 UPDATE 之后、写 commits 时抛错），验证已执行的 UPDATE 也被回滚
    orig = repair_app._insert_commit_bulk

    def boom(*a, **k):
        raise sqlite3.OperationalError("simulated ledger write failure")

    repair_app._insert_commit_bulk = boom
    r2 = client.post("/api/batch-edit", json={
        "order_ids": demo_ids[:10], "priority": "紧急", "handling_group": "二组"})
    repair_app._insert_commit_bulk = orig
    check(r2.status_code == 500, "台账写入失败返回 5xx（基础设施错误）", str(r2.status_code))
    check(snapshot() == before, "台账失败后连已执行的 UPDATE 一并回滚，数据零改动")


def scenario_undo_and_conflict(root: Path) -> None:
    print("\n=== 场景 5：大批量提交的凭号撤销与冲突判定照常工作 ===")
    db_path = root / "undo.db"
    client = repair_app.create_app(db_path).test_client()
    demo_ids = seed_demo_orders(db_path, 60)

    def biz_values():
        with connect(db_path) as c:
            return {r["id"]: (r["priority"], r["handling_group"])
                    for r in c.execute("SELECT id, priority, handling_group FROM repair_orders")}

    before = biz_values()
    r = client.post("/api/batch-edit", json={
        "order_ids": demo_ids, "priority": "紧急", "handling_group": "四组"})
    commit_no = r.get_json()["commit_no"]
    check(r.status_code == 201, "大批量批改成功", commit_no)
    check(biz_values() != before, "批改后业务值确实变化")

    # 撤销该大批量提交：应精确还原全部字段，且不触碰其他字段
    ru = client.post("/api/undo", json={"commit_no": commit_no})
    ju = ru.get_json()
    check(ru.status_code == 200 and ju["outcome"] == "success", "凭 TX 号撤销大批量提交成功",
          f"{ru.status_code} {ju.get('outcome')}")
    check(ju["restored_count"] == r.get_json()["field_change_count"],
          "撤销还原字段数 == 批改镜像字段数")
    check(biz_values() == before, "撤销后优先级/处理组精确回到批改前值")

    # 重复撤销 -> 幂等回放
    ru2 = client.post("/api/undo", json={"commit_no": commit_no})
    check(ru2.status_code == 200 and ru2.get_json().get("idempotent_replay") is True,
          "重复撤销幂等回放，不二次还原")

    # 冲突判定：再做一笔大批量，随后对其中一张单做同字段单张更正，再撤销大批量 -> 409
    r2 = client.post("/api/batch-edit", json={
        "order_ids": demo_ids, "priority": "高", "handling_group": "三组"})
    cno2 = r2.get_json()["commit_no"]
    client.post(f"/api/orders/{demo_ids[5]}/edit", json={"priority": "低"})
    rc = client.post("/api/undo", json={"commit_no": cno2})
    jc = rc.get_json()
    check(rc.status_code == 409 and jc["outcome"] == "conflict", "后续同字段更正 -> 撤销 409 冲突",
          f"{rc.status_code} {jc.get('outcome')}")
    keys = {(c["order_no"], c["field"]) for c in jc["conflicts"]}
    with connect(db_path) as c:
        tno = c.execute("SELECT order_no FROM repair_orders WHERE id=?", (demo_ids[5],)).fetchone()["order_no"]
    check(keys == {(tno, "priority")}, "冲突清单精确命中被后续修改的单/字段", str(keys))


def scenario_html_form(root: Path) -> None:
    print("\n=== 场景 6：HTML 表单批量批改路径与条数展示 ===")
    db_path = root / "html.db"
    application = repair_app.create_app(db_path)
    client = application.test_client()
    demo_ids = seed_demo_orders(db_path, 25)

    from werkzeug.datastructures import MultiDict
    form = MultiDict([
        *[("order_ids", str(i)) for i in demo_ids],
        ("priority", "紧急"),
        ("handling_group", "二组"),
        ("note", "HTML 夜间批量"),
    ])
    resp = client.post("/batch-edit", data=form, follow_redirects=True)
    html = resp.get_data(as_text=True)
    check(resp.status_code == 200, "HTML 批量表单提交后正常渲染首页")
    check("本次勾选 25 张" in html, "flash 显示本次勾选条数（去重后）")
    check("实际变更" in html and "个字段" in html, "flash 显示实际变更张数与字段数")
    check("执行 SQL" in html and "预算 200" in html, "flash 显示实际 SQL 条数与预算")

    home = client.get("/").get_data(as_text=True)
    check('id="pick-count"' in home and "已勾选" in home, "首页含实时勾选计数控件")
    # 大批量台账芯片折叠（构造一笔大提交后只显示前 12 条 + 折叠提示）
    big_ids = seed_demo_orders(db_path, 200)
    client.post("/api/batch-edit", json={"order_ids": big_ids, "priority": "紧急"})
    home2 = client.get("/").get_data(as_text=True)
    check("项镜像已折叠" in home2, "大批量台账芯片列表折叠并提示完整镜像入口")


def main() -> int:
    print(f"大批量自测临时目录：{TMP}")
    large_db = scenario_large_batch(TMP)
    scenario_interleave(TMP)
    scenario_dedup_order_and_nochange(TMP)
    scenario_rollback(TMP)
    scenario_undo_and_conflict(TMP)
    scenario_html_form(TMP)

    # 额外：直接核对大批量库中任何单条 SQL 的绑定参数不超过 999（用 set_trace_callback 无法取参数，
    # 这里从设计常量与分块循环断言：2000 id 被切成 ceil(2000/999)=3 块）
    import math
    n_chunks = math.ceil(DEMO_COUNT / repair_app.BATCH_ID_CHUNK)
    check(n_chunks == 3, f"{DEMO_COUNT} 个 id 按 999 上限切成 3 块写入临时表", str(n_chunks))

    print("\n==================================================")
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        print("失败明细：")
        for f in FAILURES:
            print("  -", f)
        print("RESULT: FAIL")
        return 1
    print("RESULT: ALL CHECKS PASSED ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
