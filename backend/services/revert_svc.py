# -*- coding: utf-8 -*-
"""稀疏映射台 · 退回试分配禁令 / 试档沙盒 / 账实对账 / 热切换。

任务 sparsemap-13 的收口规矩：

1. 正式升印落定（``promote_sign.status == '已升正'`` 且有 ``promoted_at``）后，
   退回试分配写口必须关闭。升正主行（/api/promotes/<id>/revert）、
   区段边（/api/extents/<id>/revert）、打洞边（/api/punches/<id>/revert）
   三个入口全部汇到本模块同一个判定，任何一个入口都不能写试分配边/试洞。
2. 双席（升正值班 + 区段值班）抢同一正式升去退回时，判定在
   ``BEGIN IMMEDIATE`` 事务内完成；已升正锚点只追加拦截流水并抛
   :class:`RevertForbidden`，试档集合零增长。
3. 未升正锚点的合法退回只在独立沙盒表 ``trial_alloc`` / ``trial_punch``
   落影子试档，``revert_claim.anchor_key`` 唯一约束保证并发双写只开一批。
4. 正式表与沙盒表分 lane 读取；升后残留影子在对账里标 ``stale``，
   绝不当现行（不存在把 trial 行写成 current 的路径）。
5. 热切换只切换页态/灯的只读视图状态（``switch_state``），
   永不改变正式升印定稿状态，也不放开已关闭的退回写口。
"""
from __future__ import annotations

import secrets
import sqlite3
import threading
from typing import Any

from db import connect, now_iso

BAN_CODE = "FORMAL_PROMOTED_LOCKED"
TRIAL_ALLOC_STATE = "试分配"
TRIAL_PUNCH_STATE = "试洞"
FORMAL_PROMOTED = "已升正"
REVERT_STATUS_TOKEN = "退回试分配"

# 热切换页态的进程内兜底缓存（SQLite switch_state 为持久权威，这里只做锁内缓存）。
_SWITCH_LOCK = threading.Lock()
_SWITCH_CACHE: dict[str, str] = {}


class RevertForbidden(ValueError):
    """正式升印已定稿，退回试分配被禁令拦截。"""

    def __init__(self, message: str, *, code: str = BAN_CODE, guard: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.guard = guard or {}


# ---------------------------------------------------------------------------
# 锚点解析
# ---------------------------------------------------------------------------

def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _find_promo(conn: sqlite3.Connection, *, promo_code: str = "", promo_id: Any = None) -> dict[str, Any] | None:
    if promo_id not in (None, ""):
        try:
            pid = int(promo_id)
        except (TypeError, ValueError):
            pid = None
        if pid is not None:
            row = conn.execute("SELECT * FROM promote_sign WHERE id=?", (pid,)).fetchone()
            if row:
                return dict(row)
    code = str(promo_code or "").strip()
    if code:
        row = conn.execute("SELECT * FROM promote_sign WHERE promo_code=?", (code,)).fetchone()
        if row:
            return dict(row)
    return None


def _promos_for_vol(conn: sqlite3.Connection, vol_code: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT p.* FROM promote_sign p JOIN snap_pin s ON p.snap_code = s.snap_code "
        "WHERE s.vol_code=? ORDER BY p.id DESC",
        (str(vol_code or ""),),
    ).fetchall()
    return [dict(r) for r in rows]


def _canonical_promo(conn: sqlite3.Connection, vol_code: str, explicit: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if explicit is not None:
        return explicit
    promos = _promos_for_vol(conn, vol_code)
    if not promos:
        return None
    promoted = [p for p in promos if str(p.get("status") or "") == FORMAL_PROMOTED]
    if promoted:
        return promoted[0]  # ORDER BY id DESC，取最近一次正式升印
    return promos[0]


def resolve_anchor(
    *,
    promo_code: str = "",
    promo_id: Any = None,
    ext_code: str = "",
    extent_id: Any = None,
    punch_code: str = "",
    punch_id: Any = None,
    snap_code: str = "",
    vol_code: str = "",
) -> dict[str, Any]:
    """把任意页面入口的引用收敛到同一个链锚点（通常是 PROMO:<promo_code>）。"""
    with connect() as conn:
        explicit_promo = _find_promo(conn, promo_code=promo_code, promo_id=promo_id)

        ext: dict[str, Any] | None = None
        if extent_id not in (None, ""):
            try:
                eid = int(extent_id)
            except (TypeError, ValueError):
                eid = None
            if eid is not None:
                ext = _row_to_dict(conn.execute("SELECT * FROM extent_alloc WHERE id=?", (eid,)).fetchone())
        if ext is None and str(ext_code or "").strip():
            ext = _row_to_dict(
                conn.execute("SELECT * FROM extent_alloc WHERE ext_code=?", (str(ext_code).strip(),)).fetchone()
            )

        punch: dict[str, Any] | None = None
        if punch_id not in (None, ""):
            try:
                put_id = int(punch_id)
            except (TypeError, ValueError):
                put_id = None
            if put_id is not None:
                punch = _row_to_dict(conn.execute("SELECT * FROM punch_hole WHERE id=?", (put_id,)).fetchone())
        if punch is None and str(punch_code or "").strip():
            punch = _row_to_dict(
                conn.execute("SELECT * FROM punch_hole WHERE punch_code=?", (str(punch_code).strip(),)).fetchone()
            )
        if punch is not None and ext is None:
            ext = _row_to_dict(
                conn.execute("SELECT * FROM extent_alloc WHERE ext_code=?", (punch.get("ext_code") or "",)).fetchone()
            )

        snap: dict[str, Any] | None = None
        if str(snap_code or "").strip():
            snap = _row_to_dict(
                conn.execute("SELECT * FROM snap_pin WHERE snap_code=?", (str(snap_code).strip(),)).fetchone()
            )

        resolved_vol = str(vol_code or "").strip()
        if not resolved_vol and explicit_promo is not None:
            snap_row = conn.execute(
                "SELECT * FROM snap_pin WHERE snap_code=?", (explicit_promo.get("snap_code") or "",)
            ).fetchone()
            snap = _row_to_dict(snap_row) or snap
            if snap:
                resolved_vol = str(snap.get("vol_code") or "")
        if not resolved_vol and snap is not None:
            resolved_vol = str(snap.get("vol_code") or "")
        if not resolved_vol and ext is not None:
            resolved_vol = str(ext.get("vol_code") or "")
        if not resolved_vol and punch is not None:
            host = conn.execute(
                "SELECT vol_code FROM extent_alloc WHERE ext_code=?", (punch.get("ext_code") or "",)
            ).fetchone()
            if host:
                resolved_vol = str(host["vol_code"] or "")

        promo = _canonical_promo(conn, resolved_vol, explicit_promo)

        if promo is not None:
            anchor_key = "PROMO:" + str(promo.get("promo_code") or "")
            kind = "promote"
            label = "升正主行 " + str(promo.get("promo_code") or "")
        elif ext is not None:
            anchor_key = "EXT:" + str(ext.get("ext_code") or "")
            kind = "extent"
            label = "区段边 " + str(ext.get("ext_code") or "")
        elif punch is not None:
            anchor_key = "PUNCH:" + str(punch.get("punch_code") or "")
            kind = "punch"
            label = "打洞边 " + str(punch.get("punch_code") or "")
        elif snap is not None:
            anchor_key = "SNAP:" + str(snap.get("snap_code") or "")
            kind = "snap"
            label = "快照钉 " + str(snap.get("snap_code") or "")
        else:
            anchor_key = "VOL:" + resolved_vol
            kind = "volume"
            label = "卷册 " + resolved_vol

        ext_rows = conn.execute(
            "SELECT ext_code FROM extent_alloc WHERE vol_code=? ORDER BY id", (resolved_vol,)
        ).fetchall() if resolved_vol else []
        ext_codes = [r["ext_code"] for r in ext_rows]
        punch_rows = conn.execute(
            "SELECT punch_code FROM punch_hole WHERE ext_code IN ("
            + ",".join("?" for _ in ext_codes) + ")",
            ext_codes,
        ).fetchall() if ext_codes else []
        punch_codes = [r["punch_code"] for r in punch_rows]

    return {
        "anchor_key": anchor_key,
        "kind": kind,
        "label": label,
        "vol_code": resolved_vol,
        "promo": promo,
        "promo_code": str(promo["promo_code"]) if promo else "",
        "snap": snap,
        "ext": ext,
        "punch": punch,
        "ext_codes": ext_codes,
        "punch_codes": punch_codes,
    }


# ---------------------------------------------------------------------------
# 禁令状态 / 灯 / 读模型
# ---------------------------------------------------------------------------

def _ban_reason(promo: dict[str, Any] | None) -> str:
    code = str((promo or {}).get("promo_code") or "")
    stamped = str((promo or {}).get("promoted_at") or (promo or {}).get("updated_at") or "")
    return (
        "退回禁令：正式升印 " + code + " 已于 " + stamped + " 落定（状态=已升正），"
        "升印完成后试分配写口必须关闭，禁止退回试分配；正式映射与沙盒不得混读。"
    )


def _trial_where(anchor: dict[str, Any]) -> tuple[str, tuple]:
    key = anchor["anchor_key"]
    promo_code = anchor.get("promo_code") or ""
    return "(anchor_key=? OR (? != '' AND promo_code=?))", (key, promo_code, promo_code)


def _trial_counts(conn: sqlite3.Connection, anchor: dict[str, Any]) -> dict[str, int]:
    where, params = _trial_where(anchor)
    alloc_n = int(conn.execute("SELECT COUNT(*) AS c FROM trial_alloc WHERE " + where, params).fetchone()["c"])
    punch_n = int(conn.execute("SELECT COUNT(*) AS c FROM trial_punch WHERE " + where, params).fetchone()["c"])
    promoted = bool(anchor.get("promo") and str(anchor["promo"].get("status") or "") == FORMAL_PROMOTED)
    stale = (alloc_n + punch_n) if promoted else 0
    return {"alloc": alloc_n, "punch": punch_n, "stale": int(stale)}


def build_guard(anchor: dict[str, Any]) -> dict[str, Any]:
    """根据解析好的锚点构造三页共用的禁令/灯/动作契约。"""
    promo = anchor.get("promo")
    promoted = bool(promo and str(promo.get("status") or "") == FORMAL_PROMOTED)
    # 即使状态被异常改写，只要有升印时间戳也按已定稿处理（双保险）。
    if promo and str(promo.get("promoted_at") or "").strip():
        promoted = True
    reason = _ban_reason(promo) if promoted else ""
    with connect() as conn:
        trials = _trial_counts(conn, anchor)
        switch_mode = _read_switch_mode(conn, anchor["anchor_key"])

    return {
        "ok": True,
        "ref": "",
        "anchor_key": anchor["anchor_key"],
        "anchor_kind": anchor["kind"],
        "anchor_label": anchor["label"],
        "vol_code": anchor.get("vol_code") or "",
        "promo_code": anchor.get("promo_code") or "",
        "promo": promo,
        "status": str(promo.get("status") or "") if promo else "",
        "promoted": promoted,
        # 只返回真实正式升印戳；未升正行不得用 updated_at 冒充（拒因文案内部另做兜底）。
        "promoted_at": (promo or {}).get("promoted_at") or "",
        "ban": promoted,
        "reason_code": BAN_CODE if promoted else None,
        "reason": reason,
        "banner_title": "退回禁令（正式升印后常驻）" if promoted else "退回试分配链路",
        "banner_text": reason if promoted else (
            "该链锚点尚未正式升印；退回试分配仅能在独立沙盒开出影子试档，"
            "升正落定后本入口与写口立即关闭。"
        ),
        "risk_text": "试洞跳回风险：若放行退回，打洞回收进度会从正式打洞跳回试洞，"
                     "非法退回不得标成可再洞假绿。" if promoted else "",
        "actions": {
            "revert_allowed": not promoted,
            "revert_disabled": promoted,
            "advance_only": promoted,
            "promote_allowed": bool(promo and str(promo.get("status") or "") in ("草稿", "待放行")),
        },
        # 同键页态唯一现行：正式现行灯与试分配灯永不并写为 current。
        "lights": {
            "current": {"key": "formal", "label": "正式现行", "on": True, "tone": "ok"},
            "trial": {
                "key": "trial",
                "label": "试分配/沙盒",
                "on": False,
                "tone": "warn" if trials["stale"] else "off",
                "stale_count": trials["stale"],
                "note": "升后影子试档不得当现行" if trials["stale"] else "",
            },
            "switch_mode": switch_mode,
        },
        "trial": trials,
        "ext_codes": anchor.get("ext_codes") or [],
        "punch_codes": anchor.get("punch_codes") or [],
    }


def guard_for_ref(ref: str = "") -> dict[str, Any]:
    ref = str(ref or "").strip()
    kwargs: dict[str, Any] = {}
    # 允许直接传任意编号；按前缀/表尝试解析。
    if ref:
        if ref.startswith("PRM") or ref.upper().startswith("PRM"):
            kwargs["promo_code"] = ref
        elif ref.startswith("EXT"):
            kwargs["ext_code"] = ref
        elif ref.startswith("PUN"):
            kwargs["punch_code"] = ref
        elif ref.startswith("SNP"):
            kwargs["snap_code"] = ref
        elif ref.startswith("VOL"):
            kwargs["vol_code"] = ref
        else:
            # 未知编号时让解析器按 promo/ext/punch/snap/vol 依次兜底。
            kwargs.update(promo_code=ref, ext_code=ref, punch_code=ref, snap_code=ref, vol_code=ref)
    anchor = resolve_anchor(**kwargs)
    guard = build_guard(anchor)
    guard["ref"] = ref
    return guard


def board() -> dict[str, Any]:
    """三页共用的禁令看板：按 promo / ext_code / punch_code 索引同一锚点状态。"""
    promos: dict[str, Any] = {}
    extents: dict[str, Any] = {}
    punches: dict[str, Any] = {}
    bans: list[dict[str, Any]] = []

    with connect() as conn:
        promo_rows = conn.execute("SELECT * FROM promote_sign ORDER BY id DESC").fetchall()
        ext_rows = conn.execute("SELECT * FROM extent_alloc ORDER BY id DESC").fetchall()
        punch_rows = conn.execute("SELECT * FROM punch_hole ORDER BY id DESC").fetchall()

    for row in promo_rows:
        promo = dict(row)
        anchor = resolve_anchor(promo_code=str(promo.get("promo_code") or ""), promo_id=promo.get("id"))
        g = build_guard(anchor)
        g["ref"] = str(promo.get("promo_code") or "")
        promos[g["promo_code"] or str(promo.get("id"))] = g
        if g["ban"]:
            bans.append(g)

    for row in ext_rows:
        ext = dict(row)
        anchor = resolve_anchor(ext_code=str(ext.get("ext_code") or ""), extent_id=ext.get("id"))
        g = build_guard(anchor)
        g["ref"] = str(ext.get("ext_code") or "")
        extents[str(ext.get("ext_code") or "")] = g

    for row in punch_rows:
        punch = dict(row)
        anchor = resolve_anchor(punch_code=str(punch.get("punch_code") or ""), punch_id=punch.get("id"))
        g = build_guard(anchor)
        g["ref"] = str(punch.get("punch_code") or "")
        punches[str(punch.get("punch_code") or "")] = g

    return {
        "ok": True,
        "generated_at": now_iso(),
        "ban_count": len(bans),
        "bans": bans,
        "promos": promos,
        "extents": extents,
        "punches": punches,
    }


# ---------------------------------------------------------------------------
# 对账
# ---------------------------------------------------------------------------

def reconcile(ref: str = "") -> dict[str, Any]:
    """升正主行 / 区段边 / 打洞边 / 试档沙盒账实一致核对。"""
    if str(ref or "").strip():
        anchors = [resolve_anchor(**_ref_kwargs(ref))]
    else:
        with connect() as conn:
            promo_rows = conn.execute("SELECT * FROM promote_sign ORDER BY id DESC").fetchall()
        anchors = [resolve_anchor(promo_code=str(r["promo_code"] or ""), promo_id=r["id"]) for r in promo_rows]
        if not anchors:
            with connect() as conn:
                vol_rows = conn.execute("SELECT vol_code FROM volume_book ORDER BY id").fetchall()
            anchors = [resolve_anchor(vol_code=str(r["vol_code"] or "")) for r in vol_rows]

    reports: list[dict[str, Any]] = []
    total_trial_alloc = total_trial_punch = 0
    inconsistent = 0
    for anchor in anchors:
        g = build_guard(anchor)
        issues: list[dict[str, str]] = []
        promo = anchor.get("promo")
        with connect() as conn:
            formal_ext = [dict(r) for r in conn.execute(
                "SELECT ext_code, start_lba, length_sec, status FROM extent_alloc WHERE vol_code=? ORDER BY id",
                (anchor.get("vol_code") or "",),
            ).fetchall()]
            codes = [e["ext_code"] for e in formal_ext]
            formal_punch = [dict(r) for r in conn.execute(
                "SELECT punch_code, ext_code, hole_lba, hole_len, status FROM punch_hole "
                "WHERE ext_code IN (" + ",".join("?" for _ in codes) + ") ORDER BY id",
                codes,
            ).fetchall()] if codes else []
            trial_alloc = [dict(r) for r in conn.execute(
                "SELECT trial_code, ext_code, state, batch_id, created_at FROM trial_alloc "
                "WHERE anchor_key=? OR (? != '' AND promo_code=?) ORDER BY id",
                (anchor["anchor_key"], anchor.get("promo_code") or "", anchor.get("promo_code") or ""),
            ).fetchall()]
            trial_punch = [dict(r) for r in conn.execute(
                "SELECT trial_punch_code, ext_code, state, batch_id, created_at FROM trial_punch "
                "WHERE anchor_key=? OR (? != '' AND promo_code=?) ORDER BY id",
                (anchor["anchor_key"], anchor.get("promo_code") or "", anchor.get("promo_code") or ""),
            ).fetchall()]
            log_count = conn.execute(
                "SELECT COUNT(*) AS c FROM revert_log WHERE anchor_key=?", (anchor["anchor_key"],)
            ).fetchone()["c"]

        total_trial_alloc += len(trial_alloc)
        total_trial_punch += len(trial_punch)

        if g["promoted"] and (trial_alloc or trial_punch):
            issues.append({
                "code": "PROMOTED_WITH_TRIAL_SHADOW",
                "level": "error",
                "text": "正式升印 " + g["promo_code"] + " 仍在，但挂着 "
                        + str(len(trial_alloc)) + " 条试分配边 / " + str(len(trial_punch))
                        + " 条试洞影子；影子不得当现行，须隔离不得回涨。",
            })
        if g["promoted"] and not g.get("promoted_at"):
            issues.append({"code": "MISSING_PROMOTED_AT", "level": "error",
                           "text": "正式升印 " + g["promo_code"] + " 缺少正式升印时间戳"})
        if promo and str(promo.get("status") or "") == FORMAL_PROMOTED:
            # 账实一致：升正主行关联快照所属卷的正式区段/打洞必须存在可读边。
            if not formal_ext:
                issues.append({"code": "FORMAL_EXTENT_MISSING", "level": "error",
                               "text": "升正主行 " + g["promo_code"] + " 所属卷没有正式区段边"})

        consistent = not any(i["level"] == "error" for i in issues)
        if not consistent:
            inconsistent += 1
        reports.append({
            "anchor_key": anchor["anchor_key"],
            "promo_code": g["promo_code"],
            "status": g["status"],
            "promoted_at": g["promoted_at"],
            "promoted": g["promoted"],
            "consistent": consistent,
            "issues": issues,
            "formal": {"extents": formal_ext, "punches": formal_punch},
            "trial_shadows": {"alloc": trial_alloc, "punches": trial_punch},
            "revert_log_count": int(log_count),
            "ban_reason": g["reason"],
        })

    return {
        "ok": True,
        "consistent": inconsistent == 0,
        "generated_at": now_iso(),
        "summary": {
            "anchors": len(reports),
            "promoted": sum(1 for r in reports if r["promoted"]),
            "trial_alloc_edges": total_trial_alloc,
            "trial_punch_holes": total_trial_punch,
            "inconsistent_anchors": inconsistent,
        },
        "anchors": reports,
    }


def list_trials(ref: str = "") -> dict[str, Any]:
    anchor = resolve_anchor(**_ref_kwargs(ref)) if str(ref or "").strip() else None
    with connect() as conn:
        if anchor is not None:
            key = anchor["anchor_key"]
            pc = anchor.get("promo_code") or ""
            allocs = [dict(r) for r in conn.execute(
                "SELECT * FROM trial_alloc WHERE anchor_key=? OR (? != '' AND promo_code=?) ORDER BY id",
                (key, pc, pc)).fetchall()]
            punches = [dict(r) for r in conn.execute(
                "SELECT * FROM trial_punch WHERE anchor_key=? OR (? != '' AND promo_code=?) ORDER BY id",
                (key, pc, pc)).fetchall()]
        else:
            allocs = [dict(r) for r in conn.execute("SELECT * FROM trial_alloc ORDER BY id DESC").fetchall()]
            punches = [dict(r) for r in conn.execute("SELECT * FROM trial_punch ORDER BY id DESC").fetchall()]
    return {"ok": True, "anchor_key": anchor["anchor_key"] if anchor else "",
            "trial_alloc": allocs, "trial_punch": punches,
            "counts": {"alloc": len(allocs), "punch": len(punches)}}


def _ref_kwargs(ref: str) -> dict[str, str]:
    ref = str(ref or "").strip()
    if ref.startswith("PRM"):
        return {"promo_code": ref}
    if ref.startswith("EXT"):
        return {"ext_code": ref}
    if ref.startswith("PUN"):
        return {"punch_code": ref}
    if ref.startswith("SNP"):
        return {"snap_code": ref}
    if ref.startswith("VOL"):
        return {"vol_code": ref}
    return {"promo_code": ref, "ext_code": ref, "punch_code": ref, "snap_code": ref, "vol_code": ref}


# ---------------------------------------------------------------------------
# 热切换页态
# ---------------------------------------------------------------------------

def _read_switch_mode(conn: sqlite3.Connection, anchor_key: str) -> str:
    row = conn.execute("SELECT mode FROM switch_state WHERE anchor_key=?", (anchor_key,)).fetchone()
    if row:
        return str(row["mode"] or "formal")
    with _SWITCH_LOCK:
        return _SWITCH_CACHE.get(anchor_key, "formal")


def hot_switch(ref: str = "", mode: str = "toggle", actor: str = "system") -> dict[str, Any]:
    """切换某键的页态灯（formal/trial 视图）。

    已定稿（已升正）锚点永远停在 formal 现行；切到 trial 只返回拦截，
    不写任何试档、不改升正状态。压测可反复调用，路径无锁竞争外的副作用。
    """
    kwargs = _ref_kwargs(ref) if str(ref or "").strip() else {}
    anchor = resolve_anchor(**kwargs)
    guard = build_guard(anchor)
    wanted = str(mode or "toggle").strip().lower()
    with connect() as conn:
        current = _read_switch_mode(conn, anchor["anchor_key"])
        if wanted == "toggle":
            wanted = "trial" if current == "formal" else "formal"
        if wanted not in ("formal", "trial"):
            raise ValueError("热切换模式只允许 formal 或 trial")
        blocked_switch = bool(guard["ban"] and wanted == "trial")
        effective = "formal" if blocked_switch else wanted
        ts = now_iso()
        conn.execute(
            "INSERT INTO switch_state(anchor_key, mode, actor, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(anchor_key) DO UPDATE SET mode=excluded.mode, actor=excluded.actor, updated_at=excluded.updated_at",
            (anchor["anchor_key"], effective, actor or "system", ts),
        )
        conn.execute(
            "INSERT INTO revert_log(anchor_key, promo_code, ref_kind, ref_code, seat, actor, outcome, reason_code, reason, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (anchor["anchor_key"], anchor.get("promo_code") or "", "switch", ref or anchor["anchor_key"],
             "hot-switch", actor or "system",
             "拒绝" if blocked_switch else "切换",
             BAN_CODE if blocked_switch else "HOT_SWITCH",
             guard["reason"] if blocked_switch else "热切换页态 -> " + effective,
             ts),
        )
    with _SWITCH_LOCK:
        _SWITCH_CACHE[anchor["anchor_key"]] = effective
    return {
        "ok": True,
        "anchor_key": anchor["anchor_key"],
        "wanted": wanted,
        "mode": effective,
        "current": effective,
        "switched": not blocked_switch and wanted != current,
        "blocked": blocked_switch,
        "ban": guard["ban"],
        "reason": guard["reason"] if blocked_switch else "",
        "lights": guard["lights"],
        "generated_at": ts,
    }


def switch_board() -> dict[str, Any]:
    with connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM switch_state ORDER BY updated_at DESC").fetchall()]
    with _SWITCH_LOCK:
        cache = dict(_SWITCH_CACHE)
    return {"ok": True, "states": rows, "cache": cache}


# ---------------------------------------------------------------------------
# 退回试分配（唯一写口）
# ---------------------------------------------------------------------------

def _log_attempt(
    conn: sqlite3.Connection,
    anchor: dict[str, Any],
    *,
    actor: str,
    seat: str,
    outcome: str,
    reason_code: str | None,
    reason: str,
    ref_kind: str = "",
    ref_code: str = "",
) -> None:
    conn.execute(
        "INSERT INTO revert_log(anchor_key, promo_code, ref_kind, ref_code, seat, actor, outcome, reason_code, reason, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (anchor["anchor_key"], anchor.get("promo_code") or "", ref_kind, ref_code, seat or "api",
         actor or "system", outcome, reason_code, reason, now_iso()),
    )


def _make_batch_id() -> str:
    return "RB-" + now_iso().replace("-", "").replace(":", "").replace("+0800", "").replace("+0000", "") + "-" + secrets.token_hex(3)


def revert_to_trial(
    *,
    promo_code: str = "",
    promo_id: Any = None,
    ext_code: str = "",
    extent_id: Any = None,
    punch_code: str = "",
    punch_id: Any = None,
    snap_code: str = "",
    vol_code: str = "",
    actor: str = "system",
    seat: str = "api",
) -> dict[str, Any]:
    """退回试分配唯一服务写口。

    已升正锚点 -> 抛 :class:`RevertForbidden`（HTTP 层映射 409），不写试档。
    未升正锚点 -> 开一批沙盒影子试档；同锚点并发重复调用幂等收口到同一批。
    """
    ref_kind = "generic"
    ref_code = ""
    if promo_id not in (None, "") or promo_code:
        ref_kind, ref_code = "promote", str(promo_code or promo_id)
    elif extent_id not in (None, "") or ext_code:
        ref_kind, ref_code = "extent", str(ext_code or extent_id)
    elif punch_id not in (None, "") or punch_code:
        ref_kind, ref_code = "punch", str(punch_code or punch_id)
    elif snap_code:
        ref_kind, ref_code = "snap", snap_code
    elif vol_code:
        ref_kind, ref_code = "volume", vol_code

    forbidden: RevertForbidden | None = None
    race_existing: str | None = None
    result: dict[str, Any] | None = None

    with connect() as conn:
        # 立即取写锁：与升正定稿事务串行化，保证“升印后写口关闭”线性可判。
        conn.execute("BEGIN IMMEDIATE")
        anchor = resolve_anchor(
            promo_code=promo_code, promo_id=promo_id, ext_code=ext_code, extent_id=extent_id,
            punch_code=punch_code, punch_id=punch_id, snap_code=snap_code, vol_code=vol_code,
        )
        guard = build_guard(anchor)

        if guard["ban"]:
            _log_attempt(conn, anchor, actor=actor, seat=seat, outcome="拒绝",
                         reason_code=BAN_CODE, reason=guard["reason"], ref_kind=ref_kind, ref_code=ref_code)
            forbidden = RevertForbidden(guard["reason"], guard=guard)
        else:
            existing = conn.execute(
                "SELECT * FROM revert_claim WHERE anchor_key=?", (anchor["anchor_key"],)
            ).fetchone()
            if existing is not None and str(existing["outcome"]) == "trial_opened":
                _log_attempt(conn, anchor, actor=actor, seat=seat, outcome="幂等放行",
                             reason_code="CLAIM_EXISTS", reason="同一锚点已开过试档批次 " + str(existing["batch_id"]),
                             ref_kind=ref_kind, ref_code=ref_code)
                result = {
                    "ok": True, "opened": False, "duplicate": True,
                    "anchor_key": anchor["anchor_key"], "batch_id": str(existing["batch_id"]),
                    "guard": guard,
                }
            else:
                batch_id = _make_batch_id()
                ts = now_iso()
                try:
                    conn.execute(
                        "INSERT INTO revert_claim(anchor_key, promo_code, batch_id, outcome, actor, reason, created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (anchor["anchor_key"], anchor.get("promo_code") or "", batch_id,
                         "trial_opened", actor or "system", "退回试分配开沙盒批次", ts),
                    )
                except sqlite3.IntegrityError:
                    # 双席并发：另一席已抢先认领。回滚本事务内的试探写入，收口到既有批次。
                    conn.rollback()
                    race_existing = anchor["anchor_key"]
                else:
                    alloc_n = _write_trial_batch(conn, anchor, batch_id, actor, ts, scope=ref_kind)
                    _log_attempt(conn, anchor, actor=actor, seat=seat, outcome="放行",
                                 reason_code="TRIAL_OPENED",
                                 reason="开出试分配批次 " + batch_id + "（试分配边 " + str(alloc_n["alloc"])
                                        + " / 试洞 " + str(alloc_n["punch"]) + "）",
                                 ref_kind=ref_kind, ref_code=ref_code)
                    result = {
                        "ok": True, "opened": True, "duplicate": False,
                        "anchor_key": anchor["anchor_key"], "batch_id": batch_id,
                        "counts": alloc_n, "guard": guard,
                    }

    if forbidden is not None:
        # 拦截流水已随事务提交；再补一条通用审计（独立连接，避免持锁）。
        try:
            from db import audit
            target_table = "promote_sign" if ref_kind == "promote" else (
                "punch_hole" if ref_kind == "punch" else "extent_alloc" if ref_kind == "extent" else "revert")
            audit(target_table, 0, "revert_blocked", str(forbidden), actor or "system")
        except Exception:
            pass
        raise forbidden

    if race_existing is not None:
        with connect() as conn:
            claim = conn.execute(
                "SELECT * FROM revert_claim WHERE anchor_key=?", (race_existing,)
            ).fetchone()
            batch_id = str(claim["batch_id"]) if claim else ""
            tc = _trial_count_by_batch(conn, batch_id)
        return {"ok": True, "opened": False, "duplicate": True, "race_coalesced": True,
                "anchor_key": race_existing, "batch_id": batch_id, "counts": tc}

    assert result is not None
    return result


def _trial_count_by_batch(conn: sqlite3.Connection, batch_id: str) -> dict[str, int]:
    return {
        "alloc": int(conn.execute("SELECT COUNT(*) AS c FROM trial_alloc WHERE batch_id=?", (batch_id,)).fetchone()["c"]),
        "punch": int(conn.execute("SELECT COUNT(*) AS c FROM trial_punch WHERE batch_id=?", (batch_id,)).fetchone()["c"]),
    }


def _write_trial_batch(conn: sqlite3.Connection, anchor: dict[str, Any], batch_id: str,
                       actor: str, ts: str, *, scope: str) -> dict[str, int]:
    """把正式链路边复制成沙盒影子试分配边/试洞。scope 限定本次入口对应的边。"""
    vol = anchor.get("vol_code") or ""
    ext_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM extent_alloc WHERE vol_code=? ORDER BY id", (vol,)).fetchall()]
    if scope == "extent" and anchor.get("ext") is not None:
        target_code = str(anchor["ext"].get("ext_code") or "")
        ext_rows = [e for e in ext_rows if str(e.get("ext_code") or "") == target_code]
    elif scope == "punch" and anchor.get("punch") is not None:
        host_code = str(anchor["punch"].get("ext_code") or "")
        ext_rows = [e for e in ext_rows if str(e.get("ext_code") or "") == host_code]

    alloc_n = 0
    code_seq = 0
    for ext in ext_rows:
        code_seq += 1
        trial_code = "TA-" + batch_id.split("-")[-1][:8] + "-" + str(code_seq).zfill(3)
        conn.execute(
            "INSERT INTO trial_alloc(trial_code, anchor_key, promo_code, vol_code, ext_code, "
            "start_lba, length_sec, lane, state, batch_id, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (trial_code, anchor["anchor_key"], anchor.get("promo_code") or "", vol,
             str(ext.get("ext_code") or ""), float(ext.get("start_lba") or 0),
             float(ext.get("length_sec") or 0), "trial", TRIAL_ALLOC_STATE, batch_id,
             actor or "system", ts, ts),
        )
        alloc_n += 1

    punch_n = 0
    ext_codes = [str(e.get("ext_code") or "") for e in ext_rows]
    if ext_codes:
        placeholders = ",".join("?" for _ in ext_codes)
        punch_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM punch_hole WHERE ext_code IN (" + placeholders + ") ORDER BY id", ext_codes).fetchall()]
        if scope == "punch" and anchor.get("punch") is not None:
            punch_code = str(anchor["punch"].get("punch_code") or "")
            punch_rows = [p for p in punch_rows if str(p.get("punch_code") or "") == punch_code]
        seq = 0
        for punch in punch_rows:
            seq += 1
            tp_code = "TP-" + batch_id.split("-")[-1][:8] + "-" + str(seq).zfill(3)
            conn.execute(
                "INSERT INTO trial_punch(trial_punch_code, anchor_key, promo_code, vol_code, ext_code, "
                "trial_alloc_code, hole_lba, hole_len, lane, state, batch_id, actor, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tp_code, anchor["anchor_key"], anchor.get("promo_code") or "", vol,
                 str(punch.get("ext_code") or ""), "", float(punch.get("hole_lba") or 0),
                 float(punch.get("hole_len") or 0), "trial", TRIAL_PUNCH_STATE, batch_id,
                 actor or "system", ts, ts),
            )
            punch_n += 1
    return {"alloc": alloc_n, "punch": punch_n}


def revert_log_count(anchor_key: str = "") -> int:
    with connect() as conn:
        if anchor_key:
            return int(conn.execute("SELECT COUNT(*) AS c FROM revert_log WHERE anchor_key=?", (anchor_key,)).fetchone()["c"])
        return int(conn.execute("SELECT COUNT(*) AS c FROM revert_log").fetchone()["c"])


def is_revert_status(status: Any) -> bool:
    """通用状态口把“退回试分配”当作动作而不是合法正式状态来识别。"""
    s = str(status or "").strip()
    if not s:
        return False
    return s == REVERT_STATUS_TOKEN or s.startswith(REVERT_STATUS_TOKEN) or s in (
        "退回试", "退回", "revert-trial", "revert_trial", "revert"
    )


def revert_for_row(table: str, row: dict[str, Any], actor: str) -> dict[str, Any]:
    """通用 /status 口上的退回动作：按所在表把行引用收敛到同一锚点写口。"""
    table = str(table or "")
    if table == "extent_alloc":
        return revert_to_trial(
            ext_code=str(row.get("ext_code") or ""), extent_id=row.get("id"),
            vol_code=str(row.get("vol_code") or ""), actor=actor, seat="extents-status",
        )
    if table == "punch_hole":
        return revert_to_trial(
            punch_code=str(row.get("punch_code") or ""), punch_id=row.get("id"),
            ext_code=str(row.get("ext_code") or ""), actor=actor, seat="punches-status",
        )
    if table == "promote_sign":
        return revert_to_trial(
            promo_code=str(row.get("promo_code") or ""), promo_id=row.get("id"),
            snap_code=str(row.get("snap_code") or ""), actor=actor, seat="promotes-status",
        )
    raise ValueError("未知表的退回动作: " + table)
