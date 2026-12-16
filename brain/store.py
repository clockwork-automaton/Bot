#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""store.py — brain.db：胞体、突触、kv（激素/驱力/元数据）。schema 只由这里管。

和 profiles.db / history.db 分开：大脑是一个独立器官，关掉 `brain.enable`
或者删掉 brain.db，其它模块一点不受影响（等于「失忆」，从头养）。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS neurons (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    content     TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'episodic',
    who         TEXT NOT NULL DEFAULT '',
    session     TEXT NOT NULL DEFAULT '',
    created     REAL NOT NULL,
    last_fire   REAL NOT NULL,
    fires       INTEGER NOT NULL DEFAULT 0,
    strength    REAL NOT NULL DEFAULT 0.5,
    stability   REAL NOT NULL DEFAULT 2.0,
    valence     REAL NOT NULL DEFAULT 0,
    arousal     REAL NOT NULL DEFAULT 0,
    importance  REAL NOT NULL DEFAULT 3,
    open        INTEGER NOT NULL DEFAULT 0,
    keys        TEXT NOT NULL DEFAULT '',
    vec         BLOB
);
CREATE INDEX IF NOT EXISTS idx_neurons_who ON neurons(who);
CREATE INDEX IF NOT EXISTS idx_neurons_open ON neurons(open);
CREATE TABLE IF NOT EXISTS synapses (
    a       INTEGER NOT NULL,
    b       INTEGER NOT NULL,
    weight  REAL NOT NULL,
    last    REAL NOT NULL,
    PRIMARY KEY (a, b)
);
CREATE INDEX IF NOT EXISTS idx_syn_b ON synapses(b);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value REAL NOT NULL,
    ts    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS log (
    ts    REAL NOT NULL,
    kind  TEXT NOT NULL,
    text  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS names (
    who   TEXT PRIMARY KEY,
    name  TEXT NOT NULL,
    ts    REAL NOT NULL
);
-- 全局短时流：所有会话（群/私聊）里刚发生的事，还没被海马体提炼前就能被别的会话想起。
CREATE TABLE IF NOT EXISTS stream (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    session TEXT NOT NULL,
    who     TEXT NOT NULL DEFAULT '',
    name    TEXT NOT NULL DEFAULT '',
    text    TEXT NOT NULL DEFAULT '',
    answer  TEXT NOT NULL DEFAULT '',
    kind    TEXT NOT NULL DEFAULT 'turn'
);
CREATE INDEX IF NOT EXISTS idx_stream_ts ON stream(ts);
-- 有向关系边（时序 next / 因果 causal / 预测误差修正 contradict / 实体归属 entity）
CREATE TABLE IF NOT EXISTS edges (
    src     INTEGER NOT NULL,
    dst     INTEGER NOT NULL,
    rel     TEXT NOT NULL DEFAULT 'next',
    weight  REAL NOT NULL DEFAULT 0.3,
    last    REAL NOT NULL,
    PRIMARY KEY (src, dst, rel)
);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(rel);
"""

NEURON_COLS = ("id", "content", "kind", "who", "session", "created", "last_fire", "fires",
               "strength", "stability", "valence", "arousal", "importance", "open", "keys", "vec",
               "secret")


class BrainStore:
    def __init__(self, path: str):
        self.path = str(path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()
        # 脏标记：任何写入都记下胞体 id，内存索引（index.py）下次检索前按需同步。
        # 这样不管是 MemoryNet、自愈迁移还是插件直接改库，索引都不会和库对不上。
        self._dirty: set[int] = set()
        self._dirty_all = True
        self.version = 0

    def _migrate(self) -> None:
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(neurons)").fetchall()}
        if "secret" not in cols:
            # secret：隐私标记（私聊默认 1 敏感隔离，群聊默认 0 全局共享）
            self.conn.execute("ALTER TABLE neurons ADD COLUMN secret INTEGER NOT NULL DEFAULT 0")
        # 私聊进来的记忆一律默认标成敏感隔离（secret = 1）
        self.conn.execute("UPDATE neurons SET secret = 1 WHERE session LIKE 'p%' AND secret = 0")

    def _touch(self, ids=None) -> None:
        self.version += 1
        if ids is None:
            self._dirty_all = True
        else:
            self._dirty.update(int(i) for i in ids)

    def pop_dirty(self) -> tuple[bool, set[int]]:
        """(是否需要全量重建, 变动过的胞体 id)。取走即清空。"""
        with self._lock:
            full, ids = self._dirty_all, self._dirty
            self._dirty_all, self._dirty = False, set()
        return full, ids

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ---- kv ----

    def kv_get(self, key: str) -> tuple[float, float] | None:
        with self._lock:
            row = self.conn.execute("SELECT value, ts FROM kv WHERE key = ?", (key,)).fetchone()
        return (float(row[0]), float(row[1])) if row else None

    def kv_set(self, key: str, value: float, now: float | None = None) -> None:
        now = time.time() if now is None else float(now)
        with self._lock:
            self.conn.execute(
                "INSERT INTO kv(key, value, ts) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                (key, float(value), now),
            )
            self.conn.commit()

    def kv_prefix(self, prefix: str) -> list[tuple[str, float, float]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT key, value, ts FROM kv WHERE key LIKE ?", (prefix + "%",)
            ).fetchall()
        return [(r[0], float(r[1]), float(r[2])) for r in rows]

    # ---- 日志（睡眠/巩固做了什么，给主人翻） ----

    def log(self, kind: str, text: str, now: float | None = None) -> None:
        now = time.time() if now is None else float(now)
        with self._lock:
            self.conn.execute("INSERT INTO log(ts, kind, text) VALUES(?,?,?)", (now, kind, text[:500]))
            self.conn.execute("DELETE FROM log WHERE ts < ?", (now - 30 * 86400,))
            self.conn.commit()

    def logs(self, limit: int = 10) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT ts, kind, text FROM log ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- neurons ----

    def add_neuron(self, **f: Any) -> int:
        cols = [c for c in NEURON_COLS if c != "id" and c in f]
        with self._lock:
            cur = self.conn.execute(
                f"INSERT INTO neurons({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                tuple(f[c] for c in cols),
            )
            self.conn.commit()
            nid = int(cur.lastrowid)
            self._touch([nid])
            return nid

    def update_neuron(self, nid: int, **f: Any) -> None:
        if not f:
            return
        sets = ",".join(f"{k} = ?" for k in f)
        with self._lock:
            self.conn.execute(f"UPDATE neurons SET {sets} WHERE id = ?", (*f.values(), int(nid)))
            self.conn.commit()
            self._touch([nid])

    def get_neuron(self, nid: int) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM neurons WHERE id = ?", (int(nid),)).fetchone()
        return dict(row) if row else None

    def neurons(self, where: str = "", args: tuple = (), limit: int = 20000,
                order: str = "last_fire DESC", with_vec: bool = True) -> list[dict]:
        cols = "*" if with_vec else ",".join(c for c in NEURON_COLS if c != "vec")
        sql = f"SELECT {cols} FROM neurons"
        if where:
            sql += " WHERE " + where
        sql += f" ORDER BY {order} LIMIT ?"
        with self._lock:
            rows = self.conn.execute(sql, (*args, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def delete_neurons(self, ids: list[int]) -> None:
        if not ids:
            return
        q = ",".join("?" * len(ids))
        with self._lock:
            self.conn.execute(f"DELETE FROM neurons WHERE id IN ({q})", ids)
            self.conn.execute(f"DELETE FROM synapses WHERE a IN ({q}) OR b IN ({q})", (*ids, *ids))
            self.conn.execute(f"DELETE FROM edges WHERE src IN ({q}) OR dst IN ({q})", (*ids, *ids))
            self.conn.commit()
            self._touch(ids)

    def count(self) -> tuple[int, int]:
        with self._lock:
            n = self.conn.execute("SELECT COUNT(*) FROM neurons").fetchone()[0]
            s = self.conn.execute("SELECT COUNT(*) FROM synapses").fetchone()[0]
        return int(n), int(s)

    # ---- synapses ----

    @staticmethod
    def _pair(a: int, b: int) -> tuple[int, int]:
        a, b = int(a), int(b)
        return (a, b) if a < b else (b, a)

    def strengthen(self, a: int, b: int, amount: float, now: float | None = None) -> float:
        """Hebbian：一起激活就连在一起。weight += amount × (1 - weight)。"""
        if int(a) == int(b):
            return 0.0
        now = time.time() if now is None else float(now)
        a, b = self._pair(a, b)
        with self._lock:
            row = self.conn.execute("SELECT weight FROM synapses WHERE a=? AND b=?", (a, b)).fetchone()
            w = float(row[0]) if row else 0.0
            w = min(1.0, w + float(amount) * (1.0 - w))
            self.conn.execute(
                "INSERT INTO synapses(a, b, weight, last) VALUES(?,?,?,?) "
                "ON CONFLICT(a, b) DO UPDATE SET weight=excluded.weight, last=excluded.last",
                (a, b, w, now),
            )
            self.conn.commit()
        return w

    def neighbors(self, nid: int, limit: int = 12) -> list[tuple[int, float, float]]:
        """(邻居 id, weight, last)。"""
        nid = int(nid)
        with self._lock:
            rows = self.conn.execute(
                "SELECT b, weight, last FROM synapses WHERE a = ? "
                "UNION ALL SELECT a, weight, last FROM synapses WHERE b = ? "
                "ORDER BY 2 DESC LIMIT ?",
                (nid, nid, int(limit)),
            ).fetchall()
        return [(int(r[0]), float(r[1]), float(r[2])) for r in rows]

    def synapses(self, limit: int = 50000) -> list[tuple[int, int, float, float]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT a, b, weight, last FROM synapses ORDER BY weight DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [(int(r[0]), int(r[1]), float(r[2]), float(r[3])) for r in rows]

    def set_synapse(self, a: int, b: int, weight: float, now: float | None = None) -> None:
        """衰减结算后写回：last 一并推到 now，下次只按「这次之后」的时间再衰减。"""
        now = time.time() if now is None else float(now)
        a, b = self._pair(a, b)
        with self._lock:
            self.conn.execute("UPDATE synapses SET weight=?, last=? WHERE a=? AND b=?",
                              (float(weight), now, a, b))
            self.conn.commit()

    def drop_synapses(self, pairs: list[tuple[int, int]]) -> None:
        if not pairs:
            return
        with self._lock:
            self.conn.executemany("DELETE FROM synapses WHERE a=? AND b=?",
                                  [self._pair(a, b) for a, b in pairs])
            self.conn.commit()

    # ---- 有向关系边（时序链 / 因果 / 预测误差修正） ----

    def add_edge(self, src: int, dst: int, rel: str = "next", amount: float = 0.35,
                 now: float | None = None) -> float:
        """写入或加强一条有向边 src -> dst。"""
        s, d = int(src), int(dst)
        if s <= 0 or d <= 0 or s == d:
            return 0.0
        rel_s = str(rel or "next").strip()[:24]
        now_f = time.time() if now is None else float(now)
        with self._lock:
            row = self.conn.execute(
                "SELECT weight FROM edges WHERE src=? AND dst=? AND rel=?", (s, d, rel_s)
            ).fetchone()
            w = float(row[0]) if row else 0.0
            w = min(1.0, w + float(amount) * (1.0 - w))
            self.conn.execute(
                "INSERT INTO edges(src, dst, rel, weight, last) VALUES(?,?,?,?,?) "
                "ON CONFLICT(src, dst, rel) DO UPDATE SET weight=excluded.weight, last=excluded.last",
                (s, d, rel_s, w, now_f),
            )
            self.conn.commit()
        return w

    def out_edges(self, src: int, rels: tuple[str, ...] | None = None,
                  limit: int = 8) -> list[tuple[int, str, float, float]]:
        """返回 (dst, rel, weight, last)。"""
        s = int(src)
        with self._lock:
            if rels:
                q = ",".join("?" * len(rels))
                rows = self.conn.execute(
                    f"SELECT dst, rel, weight, last FROM edges WHERE src=? AND rel IN ({q}) "
                    "ORDER BY weight DESC LIMIT ?",
                    (s, *rels, int(limit)),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT dst, rel, weight, last FROM edges WHERE src=? ORDER BY weight DESC LIMIT ?",
                    (s, int(limit)),
                ).fetchall()
        return [(int(r[0]), str(r[1]), float(r[2]), float(r[3])) for r in rows]

    def in_edges(self, dst: int, rels: tuple[str, ...] | None = None,
                 limit: int = 8) -> list[tuple[int, str, float, float]]:
        """返回 (src, rel, weight, last)。"""
        d = int(dst)
        with self._lock:
            if rels:
                q = ",".join("?" * len(rels))
                rows = self.conn.execute(
                    f"SELECT src, rel, weight, last FROM edges WHERE dst=? AND rel IN ({q}) "
                    "ORDER BY weight DESC LIMIT ?",
                    (d, *rels, int(limit)),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT src, rel, weight, last FROM edges WHERE dst=? ORDER BY weight DESC LIMIT ?",
                    (d, int(limit)),
                ).fetchall()
        return [(int(r[0]), str(r[1]), float(r[2]), float(r[3])) for r in rows]

    # ---- names（人名缓存，供睡眠巩固避免退回纯 QQ 号/代词） ----

    def set_name(self, who: str, name: str, now: float | None = None) -> None:
        who = str(who or "").strip()
        name = str(name or "").strip()
        if not who or not name or who == name or who == "self":
            return
        now = time.time() if now is None else float(now)
        with self._lock:
            self.conn.execute(
                "INSERT INTO names(who, name, ts) VALUES(?,?,?) "
                "ON CONFLICT(who) DO UPDATE SET name=excluded.name, ts=excluded.ts",
                (who, name[:40], now),
            )
            self.conn.commit()

    def get_name(self, who: str) -> str:
        who = str(who or "").strip()
        if not who:
            return ""
        with self._lock:
            row = self.conn.execute("SELECT name FROM names WHERE who = ?", (who,)).fetchone()
        return str(row[0]) if row else ""

    def close_stale_loops(self, older_than_ts: float, max_importance: float = 7.5) -> int:
        """把长期未再提起、非核心的旧 open=1 事项自动闭合，防止好奇驱力永久饱和。"""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE neurons SET open = 0 WHERE open = 1 AND last_fire < ? AND importance < ?",
                (float(older_than_ts), float(max_importance)),
            )
            self.conn.commit()
            n = int(cur.rowcount or 0)
            if n:
                self._touch(None)
            return n

    def names(self) -> dict[str, str]:
        with self._lock:
            rows = self.conn.execute("SELECT who, name FROM names").fetchall()
        return {str(r[0]): str(r[1]) for r in rows}

    def neurons_by_ids(self, ids, with_vec: bool = True) -> list[dict]:
        ids = [int(i) for i in ids]
        out: list[dict] = []
        cols = "*" if with_vec else ",".join(c for c in NEURON_COLS if c != "vec")
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            q = ",".join("?" * len(chunk))
            with self._lock:
                rows = self.conn.execute(f"SELECT {cols} FROM neurons WHERE id IN ({q})", chunk).fetchall()
            out.extend(dict(r) for r in rows)
        return out

    # ---- stream（全局短时流） ----

    def stream_add(self, ts: float, session: str, who: str, name: str, text: str,
                   answer: str = "", kind: str = "turn") -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO stream(ts, session, who, name, text, answer, kind) VALUES(?,?,?,?,?,?,?)",
                (float(ts), str(session), str(who or ""), str(name or "")[:40],
                 str(text or "")[:400], str(answer or "")[:400], str(kind)),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def stream_since(self, since_ts: float, limit: int = 600) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM stream WHERE ts >= ? ORDER BY ts DESC LIMIT ?", (float(since_ts), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def stream_prune(self, before_ts: float) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM stream WHERE ts < ?", (float(before_ts),))
            self.conn.commit()
