# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def data_dir() -> Path:
    raw = os.environ.get("SPARSEMAP_DATA")
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "data"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS volume_book(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  vol_code TEXT NOT NULL UNIQUE,
  label TEXT NOT NULL,
  sector_bytes REAL NOT NULL,
  capacity_lba REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS extent_alloc(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ext_code TEXT NOT NULL UNIQUE,
  vol_code TEXT NOT NULL,
  start_lba REAL NOT NULL,
  length_sec REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS punch_hole(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  punch_code TEXT NOT NULL UNIQUE,
  ext_code TEXT NOT NULL,
  hole_lba REAL NOT NULL,
  hole_len REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS extent_journal(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  jrn_code TEXT NOT NULL UNIQUE,
  vol_code TEXT NOT NULL,
  op_kind TEXT NOT NULL,
  payload_line TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS scrub_scan(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scrub_code TEXT NOT NULL UNIQUE,
  ext_code TEXT NOT NULL,
  expect_crc TEXT NOT NULL,
  got_crc TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS snap_pin(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  snap_code TEXT NOT NULL UNIQUE,
  vol_code TEXT NOT NULL,
  pin_lba REAL NOT NULL,
  extent_count REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS promote_sign(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  promo_code TEXT NOT NULL UNIQUE,
  snap_code TEXT NOT NULL,
  signer TEXT NOT NULL,
  gate_note TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT,
  promoted_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT,
  row_id INTEGER,
  action TEXT,
  detail TEXT,
  actor TEXT,
  created_at TEXT
);
-- 退回试分配沙盒：试分配边（影子区段）。正式映射表 extent_alloc 与本表严格分 lane。
CREATE TABLE IF NOT EXISTS trial_alloc(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trial_code TEXT NOT NULL UNIQUE,
  anchor_key TEXT NOT NULL,
  promo_code TEXT,
  vol_code TEXT NOT NULL,
  ext_code TEXT,
  start_lba REAL NOT NULL,
  length_sec REAL NOT NULL,
  lane TEXT NOT NULL DEFAULT 'trial',
  state TEXT NOT NULL DEFAULT '试分配',
  batch_id TEXT NOT NULL,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- 退回试分配沙盒：试洞（影子打洞）。
CREATE TABLE IF NOT EXISTS trial_punch(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trial_punch_code TEXT NOT NULL UNIQUE,
  anchor_key TEXT NOT NULL,
  promo_code TEXT,
  vol_code TEXT NOT NULL,
  ext_code TEXT,
  trial_alloc_code TEXT,
  hole_lba REAL NOT NULL,
  hole_len REAL NOT NULL,
  lane TEXT NOT NULL DEFAULT 'trial',
  state TEXT NOT NULL DEFAULT '试洞',
  batch_id TEXT NOT NULL,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- 每个锚点只允许开出一批试档：双席抢退回时靠唯一约束兜底，试档集合不涨第二次。
CREATE TABLE IF NOT EXISTS revert_claim(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  anchor_key TEXT NOT NULL UNIQUE,
  promo_code TEXT,
  batch_id TEXT NOT NULL,
  outcome TEXT NOT NULL,
  actor TEXT,
  reason TEXT,
  created_at TEXT
);
-- 退回拦截/放行流水（含被拒原因），压测时可据此核对连续拦截。
CREATE TABLE IF NOT EXISTS revert_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  anchor_key TEXT,
  promo_code TEXT,
  ref_kind TEXT,
  ref_code TEXT,
  seat TEXT,
  actor TEXT,
  outcome TEXT NOT NULL,
  reason_code TEXT,
  reason TEXT,
  created_at TEXT
);
-- 热切换页态：同一键只保留一个现行 lane，formal 为权威现行，trial 仅沙盒视图。
CREATE TABLE IF NOT EXISTS switch_state(
  anchor_key TEXT PRIMARY KEY,
  mode TEXT NOT NULL DEFAULT 'formal',
  actor TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_extent_vol ON extent_alloc(vol_code);
CREATE INDEX IF NOT EXISTS idx_punch_ext ON punch_hole(ext_code);
CREATE INDEX IF NOT EXISTS idx_journal_vol ON extent_journal(vol_code);
CREATE INDEX IF NOT EXISTS idx_scrub_ext ON scrub_scan(ext_code);
CREATE INDEX IF NOT EXISTS idx_snap_vol ON snap_pin(vol_code);
CREATE INDEX IF NOT EXISTS idx_trial_alloc_anchor ON trial_alloc(anchor_key);
CREATE INDEX IF NOT EXISTS idx_trial_punch_anchor ON trial_punch(anchor_key);
CREATE INDEX IF NOT EXISTS idx_revert_log_anchor ON revert_log(anchor_key);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """旧库平滑补列、回填正式升印时间戳。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(promote_sign)").fetchall()}
    if "promoted_at" not in cols:
        conn.execute("ALTER TABLE promote_sign ADD COLUMN promoted_at TEXT")
    conn.execute(
        "UPDATE promote_sign SET promoted_at=COALESCE(promoted_at, updated_at, created_at) "
        "WHERE status='已升正' AND promoted_at IS NULL"
    )


class _Conn:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type:
                self.conn.rollback()
            else:
                self.conn.commit()
        finally:
            self.conn.close()
        return False


def connect() -> _Conn:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / "sparsemap.sqlite3", timeout=10)
    conn.row_factory = sqlite3.Row
    # 并发抢退回/热切换压测下减少 database is locked；WAL 让读写不互斥。
    try:
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    return _Conn(conn)


def ensure_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
