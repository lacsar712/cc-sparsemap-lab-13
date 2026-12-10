# -*- coding: utf-8 -*-
"""sparsemap-13 验收测试：升印后退回试分配禁令三页同挂、双席争用、
失败测甲/乙、加厚面、账实对账、旧库迁移与热切换压测。

运行：python -m pytest tests/test_sparsemap13_revert.py -q
"""
from __future__ import annotations

import importlib.util
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

FRONTEND = ROOT / "frontend"


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARSEMAP_DATA", str(tmp_path / "data"))
    from db import connect, ensure_db
    from seed import seed_data
    from auth import login
    from services import promotes_svc, revert_svc

    ensure_db()
    seed_data()
    revert_svc._SWITCH_CACHE.clear()

    with connect() as conn:
        prm_a = conn.execute("SELECT * FROM promote_sign WHERE promo_code='PRM-A'").fetchone()
        ext_a1 = conn.execute("SELECT * FROM extent_alloc WHERE ext_code='EXT-A1'").fetchone()
        pun_a1 = conn.execute("SELECT * FROM punch_hole WHERE punch_code='PUN-A1'").fetchone()
    token = login("admin", "admin123")
    assert token

    def http(method, path, body=None, token_override=None):
        import http_core
        headers = {"X-Sparsemap-Token": token_override or token, "Content-Type": "application/json"}
        return http_core.handle(method, path, body or {}, {}, headers)

    return {
        "tmp": tmp_path,
        "token": token,
        "http": http,
        "prm_a_id": int(prm_a["id"]),
        "ext_a1_id": int(ext_a1["id"]),
        "pun_a1_id": int(pun_a1["id"]),
        "promotes": promotes_svc,
        "revert": revert_svc,
        "connect": connect,
    }


def promote_prm_a(world):
    item = world["promotes"].update_status(world["prm_a_id"], "已升正", "admin")
    assert item["status"] == "已升正"
    assert item["promoted_at"]
    return item


def trial_table_counts(world):
    with world["connect"]() as conn:
        alloc = conn.execute("SELECT COUNT(*) AS c FROM trial_alloc").fetchone()["c"]
        punch = conn.execute("SELECT COUNT(*) AS c FROM trial_punch").fetchone()["c"]
        claims = conn.execute("SELECT COUNT(*) AS c FROM revert_claim").fetchone()["c"]
        logs = conn.execute("SELECT COUNT(*) AS c FROM revert_log WHERE outcome='拒绝'").fetchone()["c"]
    return {"alloc": int(alloc), "punch": int(punch), "claims": int(claims), "block_logs": int(logs)}


def load_stress_module():
    path = ROOT / "scripts" / "hot_switch_stress.py"
    spec = importlib.util.spec_from_file_location("hot_switch_stress_13", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 升印时间戳 + 定稿不可反悔
# ---------------------------------------------------------------------------

def test_promote_stamps_timestamp_and_is_final(world):
    item = promote_prm_a(world)
    first_ts = item["promoted_at"]

    rows = world["promotes"].list_items()
    prm = next(r for r in rows if r["promo_code"] == "PRM-A")
    assert prm["promoted_at"] == first_ts

    # 敲定后不许反悔：改回待放行必须被退回禁令挡住（通用状态口同样）。
    with pytest.raises(ValueError) as exc:
        world["promotes"].update_status(world["prm_a_id"], "待放行", "admin")
    assert "退回禁令" in str(exc.value) and "不许反悔" in str(exc.value)

    # 重复升正幂等：原升印时间戳保留。
    again = world["promotes"].update_status(world["prm_a_id"], "已升正", "admin")
    assert again["promoted_at"] == first_ts

    # HTTP 列表能读出正式升印时间戳。
    st, raw, ct, *_ = world["http"]("GET", "/api/promotes")
    assert st == 200 and ct.startswith("application/json")
    import json
    data = json.loads(raw)
    prm_http = next(r for r in data["items"] if r["promo_code"] == "PRM-A")
    assert prm_http["status"] == "已升正" and prm_http["promoted_at"]


# ---------------------------------------------------------------------------
# 失败测甲：试分配行不得回写，正式升仍在、边不涨
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"promo_code": "PRM-A"},
    {"promo_id": "PRM-A"},  # 非数字 id 走 code 兜底前先按 ref 路由；这里用真实 id 另测
])
def test_failure_a_service_entries_all_blocked(world, kwargs):
    promote_prm_a(world)
    if kwargs.get("promo_id") == "PRM-A":
        kwargs = {"promo_id": world["prm_a_id"]}
    before = trial_table_counts(world)
    assert before["alloc"] == 0 and before["punch"] == 0

    with pytest.raises(world["revert"].RevertForbidden) as exc:
        world["revert"].revert_to_trial(actor="tester", seat="unit", **kwargs)
    assert "退回禁令" in str(exc.value) and "PRM-A" in str(exc.value)
    assert exc.value.guard["ban"] is True

    after = trial_table_counts(world)
    assert after["alloc"] == 0 and after["punch"] == 0 and after["claims"] == 0
    assert after["block_logs"] >= 1

    # 正式升正主行仍在且状态未被改写。
    prm = world["promotes"].get_item(world["prm_a_id"])
    assert prm["status"] == "已升正" and prm["promoted_at"]


def test_failure_a_http_three_families_and_generic_status_ports(world):
    import json
    promote_prm_a(world)

    calls = [
        ("POST", f"/api/promotes/{world['prm_a_id']}/revert", {}),
        ("POST", f"/api/extents/{world['ext_a1_id']}/revert", {}),
        ("POST", f"/api/punches/{world['pun_a1_id']}/revert", {}),
        ("POST", "/api/revert", {"promo_code": "PRM-A"}),
        ("POST", "/api/revert-to-trial", {"ext_code": "EXT-A2"}),
        # 通用状态口把“退回试分配”当动作，也必须汇到同一禁令。
        ("POST", f"/api/extents/{world['ext_a1_id']}/status", {"status": "退回试分配"}),
        ("POST", f"/api/promotes/{world['prm_a_id']}/status", {"status": "退回试分配"}),
        ("POST", f"/api/punches/{world['pun_a1_id']}/status", {"status": "退回试分配"}),
    ]
    for method, path, body in calls:
        st, raw, _ct, *_ = world["http"](method, path, body)
        payload = json.loads(raw)
        assert "退回禁令" in str(payload.get("error") or payload.get("reason")), (path, payload)
        # 所有退回入口（专用 /revert、通用 /api/revert、通用 /status 带退回动作）统一 409 + blocked。
        assert st == 409 and payload.get("blocked") is True, (path, st, payload)

    counts = trial_table_counts(world)
    assert counts["alloc"] == 0 and counts["punch"] == 0 and counts["claims"] == 0

    # 正式账行数不变：5 卷、5 区段、2 打洞（种子基线）。
    with world["connect"]() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM extent_alloc").fetchone()["c"] == 5
        assert conn.execute("SELECT COUNT(*) AS c FROM punch_hole").fetchone()["c"] == 2
        assert conn.execute("SELECT status FROM promote_sign WHERE promo_code='PRM-A'").fetchone()["status"] == "已升正"


# ---------------------------------------------------------------------------
# 失败测乙：打洞进度列表不得把非法退回涂成可再洞假绿
# ---------------------------------------------------------------------------

def test_failure_b_punch_progress_is_risk_red_not_fake_green(world):
    import json
    promote_prm_a(world)

    board = world["revert"].board()
    pg = board["punches"]["PUN-A1"]
    assert pg["ban"] is True
    assert "试洞跳回风险" in pg["risk_text"]
    assert pg["actions"]["revert_allowed"] is False
    assert pg["actions"]["advance_only"] is True
    # 试分配灯与现行灯禁并写：现行亮、试分配不亮。
    assert pg["lights"]["current"]["on"] is True
    assert pg["lights"]["trial"]["on"] is False

    st, raw, *_ = world["http"]("GET", "/api/revert/board")
    assert st == 200
    http_board = json.loads(raw)
    assert http_board["punches"]["PUN-A1"]["ban"] is True
    assert "试洞跳回风险" in http_board["punches"]["PUN-A1"]["risk_text"]

    # 对账：无影子时账实一致。
    rec = world["revert"].reconcile("PUN-A1")
    assert rec["consistent"] is True
    assert rec["summary"]["trial_alloc_edges"] == 0
    assert rec["summary"]["trial_punch_holes"] == 0


def test_ui_contract_markers_and_served_pages(world):
    token = world["token"]
    for path, markers in {
        "/extents.html": ["退回禁令", "revert-ban-tag", "revert-ban-banner", "btn-guard-refresh"],
        "/promotes.html": ["退回禁令", "正式升印时间戳", "revert-ban-tag", "promoted_at" if False else "btn-guard-refresh"],
        "/punches.html": ["试洞跳回风险", "退回禁令", "revert-ban-tag", "btn-guard-refresh"],
    }.items():
        st, raw, ct, *_ = world["http"]("GET", path)
        assert st == 200 and "text/html" in ct
        text = raw.decode("utf-8")
        for marker in markers:
            assert marker in text, (path, marker)

    ext_js = (FRONTEND / "js/pages/extents.js").read_text(encoding="utf-8")
    pun_js = (FRONTEND / "js/pages/punches.js").read_text(encoding="utf-8")
    prm_js = (FRONTEND / "js/pages/promotes.js").read_text(encoding="utf-8")
    common = (FRONTEND / "js/common.js").read_text(encoding="utf-8")
    assert "退回禁令" in ext_js and "/revert" in ext_js and "ext-revert-blocked" in ext_js
    assert "试洞跳回风险" in pun_js and "punch-risk-chip" in pun_js and "punch-revert-blocked" in pun_js
    assert "正式升印时间戳" in prm_js and "promoted-at" in prm_js and "promo-revert-blocked" in prm_js
    # 时间戳列只认真实 promoted_at：未升正/阻断行必须显示“未升印”，不得用 updated_at 冒充。
    assert "未升印" in prm_js and "row.promoted_at" in prm_js and "g.promo.promoted_at" in prm_js
    assert "/api/revert/board" in common and "light-dot" in common
    css = (FRONTEND / "css/sparsemap.css").read_text(encoding="utf-8")
    assert ".revert-ban-tag" in css and ".risk-chip" in css and ".light-dot" in css

    # 未登录访问守卫看板必须 401/302 类拦截（这里直接给无 token 请求）。
    import http_core
    st, raw, *_ = http_core.handle("GET", "/api/revert/board", None, {}, {})
    assert st == 401


# ---------------------------------------------------------------------------
# 争用失败测：升正与区段两名值班抢同一正式升
# ---------------------------------------------------------------------------

def test_contention_two_seats_race_same_formal_promotion(world):
    import json
    promote_prm_a(world)
    barrier = threading.Barrier(2)
    results = []
    lock = threading.Lock()

    def seat_promote():
        barrier.wait(timeout=10)
        st, raw, *_ = world["http"]("POST", f"/api/promotes/{world['prm_a_id']}/revert", {})
        with lock:
            results.append(("promote", st, json.loads(raw)))

    def seat_extent():
        barrier.wait(timeout=10)
        st, raw, *_ = world["http"]("POST", f"/api/extents/{world['ext_a1_id']}/revert", {})
        with lock:
            results.append(("extent", st, json.loads(raw)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(seat_promote)
        f2 = pool.submit(seat_extent)
        f1.result(timeout=30)
        f2.result(timeout=30)

    assert len(results) == 2
    for seat, st, payload in results:
        assert st == 409, (seat, st, payload)
        assert payload["blocked"] is True and "退回禁令" in payload["error"]
    counts = trial_table_counts(world)
    assert counts["alloc"] == 0 and counts["punch"] == 0 and counts["claims"] == 0


def test_hot_switch_stress_module_is_green(world, tmp_path):
    """热切换压测必须同绿：拦截连续零失败、试档零增长、对账一致。"""
    mod = load_stress_module()
    m = mod.run_stress(rounds=12, workers=4, data_dir=tmp_path / "stress-db")
    assert m["green"] is True, m
    assert m["leaked_success"] == 0
    assert m["blocked"] == m["revert_attempts"]
    assert m["switch_illegal"] == 0
    assert m["trial_counts"] == {"alloc": 0, "punch": 0}
    assert m["reconcile_consistent"] is True


def test_hot_switch_endpoint_keeps_promoted_anchor_formal(world):
    promote_prm_a(world)
    blocked = world["revert"].hot_switch(ref="PRM-A", mode="trial", actor="tester")
    assert blocked["blocked"] is True and blocked["mode"] == "formal"
    assert blocked["lights"]["current"]["on"] is True

    moved = world["revert"].hot_switch(ref="VOL-B", mode="toggle", actor="tester")
    assert moved["mode"] == "trial" and moved["switched"] is True

    import json
    st, raw, *_ = world["http"]("POST", "/api/revert/hot-switch",
                                {"ref": "PRM-A", "mode": "trial"})
    assert st == 200
    payload = json.loads(raw)
    assert payload["blocked"] is True and payload["mode"] == "formal"


# ---------------------------------------------------------------------------
# 合法（未升正）链路：双席并发只开一批，试档集合不双写
# ---------------------------------------------------------------------------

def test_open_chain_double_race_opens_exactly_one_batch(world):
    # 不升正：EXT-B1 属于 VOL-B，没有任何升正单，锚点为 EXT:EXT-B1。
    barrier = threading.Barrier(2)
    outcomes = []
    lock = threading.Lock()

    def call():
        barrier.wait(timeout=10)
        try:
            r = world["revert"].revert_to_trial(ext_code="EXT-B1", actor="racer", seat="extents")
            with lock:
                outcomes.append(("ok", r))
        except Exception as exc:  # noqa: BLE001
            with lock:
                outcomes.append(("err", repr(exc)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        fs = [pool.submit(call), pool.submit(call)]
        for f in fs:
            f.result(timeout=30)

    assert all(kind == "ok" for kind, _ in outcomes), outcomes
    batches = {r.get("batch_id") for _, r in outcomes}
    assert len(batches) == 1
    opened = [r for _, r in outcomes if r.get("opened")]
    coalesced = [r for _, r in outcomes if r.get("duplicate")]
    assert len(opened) == 1 and len(coalesced) == 1, outcomes

    with world["connect"]() as conn:
        claims = conn.execute("SELECT COUNT(*) AS c FROM revert_claim WHERE anchor_key='EXT:EXT-B1'").fetchone()["c"]
        alloc = conn.execute("SELECT COUNT(*) AS c FROM trial_alloc WHERE anchor_key='EXT:EXT-B1'").fetchone()["c"]
        punch = conn.execute("SELECT COUNT(*) AS c FROM trial_punch WHERE anchor_key='EXT:EXT-B1'").fetchone()["c"]
    assert claims == 1 and alloc == 1 and punch == 0  # EXT-B1 只有一条边、无打洞

    # 再调一次幂等收口，不涨。
    again = world["revert"].revert_to_trial(ext_code="EXT-B1", actor="later", seat="extents")
    assert again["duplicate"] is True
    with world["connect"]() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM trial_alloc WHERE anchor_key='EXT:EXT-B1'").fetchone()["c"] == 1


# ---------------------------------------------------------------------------
# 加厚甲：升后残留影子试档不得回涨，对账标不一致且不当现行
# ---------------------------------------------------------------------------

def test_thickened_a_legacy_shadow_never_grows_and_is_flagged(world):
    promote_prm_a(world)
    ts = "2026-12-10T08:00:00+08:00"
    with world["connect"]() as conn:
        conn.execute(
            "INSERT INTO trial_alloc(trial_code, anchor_key, promo_code, vol_code, ext_code, "
            "start_lba, length_sec, lane, state, batch_id, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("TA-LEGACY-1", "PROMO:PRM-A", "PRM-A", "VOL-A", "EXT-A1",
             0, 4096, "trial", "试分配", "BATCH-LEGACY", "old-bug", ts, ts),
        )
        conn.execute(
            "INSERT INTO trial_punch(trial_punch_code, anchor_key, promo_code, vol_code, ext_code, "
            "trial_alloc_code, hole_lba, hole_len, lane, state, batch_id, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("TP-LEGACY-1", "PROMO:PRM-A", "PRM-A", "VOL-A", "EXT-A1", "TA-LEGACY-1",
             1024, 512, "trial", "试洞", "BATCH-LEGACY", "old-bug", ts, ts),
        )

    # 12 次混合并发退回（服务 + HTTP 三入口），影子必须原地不涨。
    blocked = []
    spray_lock = threading.Lock()

    def spray(i):
        if i % 3 == 0:
            try:
                world["revert"].revert_to_trial(promo_code="PRM-A", actor="spray", seat="x")
            except world["revert"].RevertForbidden:
                with spray_lock:
                    blocked.append(i)
            else:
                raise AssertionError("服务口退回未被拦截: " + str(i))
        elif i % 3 == 1:
            st, raw, *_ = world["http"]("POST", f"/api/extents/{world['ext_a1_id']}/revert", {})
            assert st == 409, (i, st, raw)
            with spray_lock:
                blocked.append(i)
        else:
            st, raw, *_ = world["http"]("POST", f"/api/punches/{world['pun_a1_id']}/revert", {})
            assert st == 409, (i, st, raw)
            with spray_lock:
                blocked.append(i)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(spray, range(12)))
    assert sorted(blocked) == list(range(12))

    with world["connect"]() as conn:
        alloc_codes = [r["trial_code"] for r in conn.execute("SELECT trial_code FROM trial_alloc").fetchall()]
        punch_codes = [r["trial_punch_code"] for r in conn.execute("SELECT trial_punch_code FROM trial_punch").fetchall()]
    assert alloc_codes == ["TA-LEGACY-1"] and punch_codes == ["TP-LEGACY-1"]

    rec = world["revert"].reconcile("PRM-A")
    assert rec["consistent"] is False
    codes = {i["code"] for a in rec["anchors"] for i in a["issues"]}
    assert "PROMOTED_WITH_TRIAL_SHADOW" in codes

    g = world["revert"].guard_for_ref("EXT-A1")
    assert g["ban"] is True and g["trial"]["stale"] == 2
    assert g["lights"]["trial"]["stale_count"] == 2

    # 正式读模型绝不把影子当现行：区段/打洞/门快照仍是正式行。
    from services import extents_svc, punches_svc, map_gate
    ext_codes = {r["ext_code"] for r in extents_svc.list_items()}
    punch_codes_formal = {r["punch_code"] for r in punches_svc.list_items()}
    assert "TA-LEGACY-1" not in ext_codes and "TP-LEGACY-1" not in punch_codes_formal
    snap = map_gate.snapshot("VOL-A")
    assert {e["ext_code"] for e in snap["extents"]} == {"EXT-A1", "EXT-A2", "EXT-NEW"} or \
        {e["ext_code"] for e in snap["extents"]} >= {"EXT-A1", "EXT-A2"}
    assert all(str(e.get("lane", "formal")) != "trial" for e in snap["extents"])
    assert any(p["promo_code"] == "PRM-A" and p["status"] == "已升正" for p in snap["promotes"])


# ---------------------------------------------------------------------------
# 旧 docker 数据卷（无 promoted_at 列）平滑迁移 + 回填
# ---------------------------------------------------------------------------

def test_legacy_schema_migration_backfills_promoted_at(tmp_path, monkeypatch):
    import sqlite3
    data_dir = tmp_path / "legacy-data"
    data_dir.mkdir()
    db_path = data_dir / "sparsemap.sqlite3"
    old = sqlite3.connect(db_path)
    old.executescript(
        """
        CREATE TABLE promote_sign(
          id INTEGER PRIMARY KEY AUTOINCREMENT, promo_code TEXT NOT NULL UNIQUE,
          snap_code TEXT NOT NULL, signer TEXT NOT NULL, gate_note TEXT NOT NULL,
          status TEXT NOT NULL, note TEXT, actor TEXT, created_at TEXT, updated_at TEXT
        );
        INSERT INTO promote_sign(promo_code, snap_code, signer, gate_note, status, created_at, updated_at)
        VALUES ('PRM-OLD','SNP-OLD','老值班','旧库已升正','已升正','2026-11-01T09:00:00+08:00','2026-11-02T10:30:00+08:00');
        """
    )
    old.commit()
    old.close()

    monkeypatch.setenv("SPARSEMAP_DATA", str(data_dir))
    from db import ensure_db
    ensure_db()  # 补列 + 回填
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT promoted_at FROM promote_sign WHERE promo_code='PRM-OLD'").fetchone()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(promote_sign)").fetchall()}
    assert "promoted_at" in cols
    assert row["promoted_at"] == "2026-11-02T10:30:00+08:00"

    from services import revert_svc
    g = revert_svc.guard_for_ref("PRM-OLD")
    assert g["promoted"] is True and g["ban"] is True
    with pytest.raises(revert_svc.RevertForbidden):
        revert_svc.revert_to_trial(promo_code="PRM-OLD", actor="migration-test")
