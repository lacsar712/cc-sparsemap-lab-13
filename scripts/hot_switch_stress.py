#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sparsemap-13 热切换压测脚本。

场景：PRM-A（SNP-A / VOL-A）正式升印落定后，
  - 升正值班与区段值班（乃至打洞入口）并发抢同一正式升去退回试分配；
  - 热切换线程同时反复切换页态灯（试图把已升印锚点切到 trial 视图）。
验收线：
  1. 每一次退回都被 RevertForbidden 干净拦截（连续零失败、无意外异常、无成功漏写）；
  2. 试档集合（trial_alloc / trial_punch 中挂 PROMO:PRM-A 的边）始终为 0；
  3. 热切换不能把已定稿锚点切离 formal 现行；
  4. 对账 consistent=True。
用法：python scripts/hot_switch_stress.py [轮次] [并发线程]
退出码 0 = 绿灯（过线），非 0 = 红灯（未过线）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def run_stress(rounds: int = 30, workers: int = 8, data_dir: str | Path | None = None) -> dict:
    data_path = Path(data_dir) if data_dir else Path(os.environ.get("SPARSEMAP_DATA") or tempfile.mkdtemp(prefix="sm-hot-"))
    data_path.mkdir(parents=True, exist_ok=True)
    os.environ["SPARSEMAP_DATA"] = str(data_path)

    from seed import seed_data
    from db import connect
    from services import promotes_svc, revert_svc

    seed_data()
    with connect() as conn:
        prm = conn.execute("SELECT id FROM promote_sign WHERE promo_code='PRM-A'").fetchone()
        promo_id = int(prm["id"])
    promoted = promotes_svc.update_status(promo_id, "已升正", "hot-switch-setup")
    assert promoted["status"] == "已升正" and promoted["promoted_at"], "PRM-A 升印失败"

    metrics = {"revert_attempts": 0, "blocked": 0, "leaked_success": 0,
               "switch_attempts": 0, "switch_blocked": 0, "switch_illegal": 0,
               "errors": []}
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def record_error(exc: BaseException, where: str) -> None:
        with lock:
            metrics["errors"].append(where + ": " + repr(exc) + "\n" + traceback.format_exc(limit=2))

    refs = [
        {"promo_code": "PRM-A"},
        {"promo_id": promo_id},
        {"ext_code": "EXT-A1"},
        {"ext_code": "EXT-A2"},
        {"punch_code": "PUN-A1"},
        {"vol_code": "VOL-A"},
        {"snap_code": "SNP-A"},
    ]

    def revert_once(i: int) -> None:
        kw = refs[i % len(refs)]
        seat = "promotes" if i % 2 == 0 else "extents"
        with lock:
            metrics["revert_attempts"] += 1
        try:
            revert_svc.revert_to_trial(actor="stress-seat-" + str(i % workers), seat=seat, **kw)
            with lock:
                metrics["leaked_success"] += 1
        except revert_svc.RevertForbidden:
            with lock:
                metrics["blocked"] += 1
        except Exception as exc:  # 任何非禁令异常都算压测失败
            record_error(exc, "revert#" + str(i))

    def two_seat_race() -> None:
        """争用失败测：升正与区段两名值班同时抢同一正式升去退回。"""
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        try:
            revert_svc.revert_to_trial(promo_id=promo_id, actor="duty-promote", seat="promotes")
            with lock:
                metrics["leaked_success"] += 1
        except revert_svc.RevertForbidden:
            with lock:
                metrics["blocked"] += 1
                metrics["revert_attempts"] += 1
        except Exception as exc:
            record_error(exc, "seat-promote-race")

        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        try:
            revert_svc.revert_to_trial(ext_code="EXT-A1", actor="duty-extent", seat="extents")
            with lock:
                metrics["leaked_success"] += 1
        except revert_svc.RevertForbidden:
            with lock:
                metrics["blocked"] += 1
                metrics["revert_attempts"] += 1
        except Exception as exc:
            record_error(exc, "seat-extent-race")

    def switch_loop(tag: str, iterations: int) -> None:
        for i in range(iterations):
            with lock:
                metrics["switch_attempts"] += 1
            try:
                r = revert_svc.hot_switch(ref="PRM-A", mode="trial", actor="hot-switch-" + tag)
                if r.get("blocked") and r.get("mode") == "formal":
                    with lock:
                        metrics["switch_blocked"] += 1
                else:
                    with lock:
                        metrics["switch_illegal"] += 1
                        metrics["errors"].append("hot-switch 把已升正锚点切离 formal: " + str(r.get("mode")))
                # 非升正链路上的正常热切换不得影响 PRM-A 拦截。
                revert_svc.hot_switch(ref="VOL-B", mode="toggle", actor="hot-switch-" + tag)
            except Exception as exc:
                record_error(exc, "switch-" + tag + "#" + str(i))

    switch_threads = [threading.Thread(target=switch_loop, args=(str(t), rounds), daemon=True)
                      for t in range(2)]
    race_thread = threading.Thread(target=two_seat_race, daemon=True)
    for t in switch_threads:
        t.start()
    race_thread.start()

    total_calls = rounds * workers
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(revert_once, range(total_calls)))

    race_thread.join(timeout=30)
    for t in switch_threads:
        t.join(timeout=60)

    trials = revert_svc.list_trials("PRM-A")
    rec = revert_svc.reconcile("PRM-A")
    log_n = revert_svc.revert_log_count("PROMO:PRM-A")
    assert trials["counts"] == {"alloc": 0, "punch": 0}, "试档集合增长: " + str(trials["counts"])
    assert rec["consistent"] is True, "对账不齐: " + str(rec["anchors"][0]["issues"] if rec["anchors"] else None)
    # 每次退回调用恰好一条拒绝流水（争用两席也计入）。
    expected_block_logs = metrics["revert_attempts"]
    green = (
        not metrics["errors"]
        and metrics["leaked_success"] == 0
        and metrics["blocked"] == metrics["revert_attempts"]
        and metrics["switch_illegal"] == 0
        and trials["counts"] == {"alloc": 0, "punch": 0}
        and rec["consistent"] is True
        and log_n >= expected_block_logs
    )
    metrics.update({
        "green": green,
        "trial_counts": trials["counts"],
        "reconcile_consistent": rec["consistent"],
        "block_logs": log_n,
        "data_dir": str(data_path),
        "expected_block_logs": expected_block_logs,
    })
    return metrics


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    m = run_stress(rounds=rounds, workers=workers)
    print("=" * 72)
    print("sparsemap-13 热切换压测报告")
    print("  退回调用: " + str(m["revert_attempts"]) + "  干净拦截: " + str(m["blocked"]) +
          "  漏写成功: " + str(m["leaked_success"]))
    print("  热切换调用: " + str(m["switch_attempts"]) + "  拦截切trial: " + str(m["switch_blocked"]) +
          "  非法切换: " + str(m["switch_illegal"]))
    print("  试档集合: " + str(m["trial_counts"]) + "  对账一致: " + str(m["reconcile_consistent"]))
    print("  拦截流水(PROMO:PRM-A): " + str(m["block_logs"]) + " / 期望 " + str(m["expected_block_logs"]))
    if m["errors"]:
        print("  异常明细:")
        for e in m["errors"][:10]:
            print("   - " + e.splitlines()[0])
    print("-" * 72)
    print("热切换压测结论：" + ("绿灯 —— 退回拦截连续零失败，试档零增长，页态唯一现行" if m["green"]
                              else "红灯 —— 未过线，第二目标不通过"))
    print("=" * 72)
    return 0 if m["green"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
