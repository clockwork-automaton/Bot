#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""profiles.py — 群友档案：按 QQ 号长期记住「谁问过什么、查过什么」。

两层设计（对应 2026-10-11 的方案 ①+②）：
- ① 规则层（零 token）：每次触发回复，把问句/查过的工具记成一条 fact，
  纯 SQLite，不花一分钱。
- ② 提炼层（少量 token）：攒够 N 条新 fact 后，调一次小模型把它们提炼成
  两三句人物画像存下来；之后这个人每次说话，画像作为「关于这个人你记得」
  注进 system。画像百来字，提炼一人一次，成本可忽略。

库结构：
- facts(id 自增, qq, name, ts, text) —— 只追加，永不删（档案就是要长期记）；
- persona(qq 主键, name, text, built_at, fact_mark) —— fact_mark 是提炼时
  已覆盖到的 fact id，用来数「攒够没有」。
- persona_state(scope, ident, key, source, updated_at) —— 人格自适应/按人不同人格
  的状态（设计文档 §10.3）：scope="user" 记「这个人对应哪层人格」，
  scope="group" 记群氛围选出的层。惰性迁移：老库首次初始化就补上这张表，
  不碰 facts/persona 两表里已有的任何一行。

注意：单写连接、用完即关（bot 里都是低频短事务，不值得养长连接）。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    qq    INTEGER NOT NULL,
    name  TEXT NOT NULL DEFAULT '',
    ts    REAL NOT NULL,
    text  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_qq ON facts(qq, id);
CREATE TABLE IF NOT EXISTS persona (
    qq        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL DEFAULT '',
    text      TEXT NOT NULL,
    built_at  REAL NOT NULL,
    fact_mark INTEGER NOT NULL DEFAULT 0
);
-- 人格自适应 / 按人不同人格（设计文档 §10.3）的状态表。
-- 惰性迁移：本文件每次初始化都 executescript(_SCHEMA)，老库缺这张表会就地补上，
-- 不动 facts / persona 两张已有表里的任何一行。
CREATE TABLE IF NOT EXISTS persona_state (
    scope      TEXT NOT NULL,          -- "user"（按人）/ "group"（按群氛围）
    ident      TEXT NOT NULL,          -- 群聊里是 QQ 号；群维度是群号
    key        TEXT NOT NULL,          -- 选中的 persona key
    source     TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (scope, ident)
);
-- 生命状态（life.py）：只存“会衰减的标量”，按需惰性结算，不养后台循环。
CREATE TABLE IF NOT EXISTS life_state (
    key        TEXT PRIMARY KEY,
    value      REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
-- 对每个人的熟悉度：互动累加、按天数衰减（读取时结算）。
CREATE TABLE IF NOT EXISTS relationships (
    qq          TEXT PRIMARY KEY,
    familiarity REAL NOT NULL DEFAULT 0,
    last_ts     REAL NOT NULL DEFAULT 0
);
-- 对每个人的好感度（affinity.py）：0~100，主人固定满分，其他人默认「熟人」档。
-- 和 relationships 分开：熟悉度是「聊得多不多」，好感是「聊得开不开心」，
-- 一个天天来骂人的也能很熟，但不该因此被当成亲近的人。
CREATE TABLE IF NOT EXISTS affinity (
    qq          TEXT PRIMARY KEY,
    score       REAL NOT NULL DEFAULT 55,
    reason      TEXT NOT NULL DEFAULT '',
    delta       REAL NOT NULL DEFAULT 0,
    updated_ts  REAL NOT NULL DEFAULT 0
);
-- 语气语料库（voice.py）：从聊天记录里攒「像人」的句子，按话题挑几条注入。
-- weight 会被「有没有人接话」加减，last_used 用来做衰减 —— 越用越准，长期不用就沉底。
CREATE TABLE IF NOT EXISTS voice_samples (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    text      TEXT NOT NULL UNIQUE,
    source    TEXT NOT NULL DEFAULT '',
    tags      TEXT NOT NULL DEFAULT '',
    weight    REAL NOT NULL DEFAULT 1,
    uses      INTEGER NOT NULL DEFAULT 0,
    ts        REAL NOT NULL DEFAULT 0,
    last_used REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_voice_weight ON voice_samples(weight DESC, last_used DESC);
-- 短期情绪（emotion.py）：valence/arousal 两个标量，分钟级半衰期，事件驱动。
-- 和 life_state 的「心情」分开：那边是几小时的底色，这里是「刚才那一句」。
CREATE TABLE IF NOT EXISTS emotion_state (
    key        TEXT PRIMARY KEY,
    value      REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
-- 情绪事件流：为什么烦/为什么来劲。只留 24 小时，够模型回看，不会无限长。
CREATE TABLE IF NOT EXISTS emotion_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    qq      TEXT NOT NULL DEFAULT '',
    kind    TEXT NOT NULL DEFAULT '',
    dv      REAL NOT NULL DEFAULT 0,
    da      REAL NOT NULL DEFAULT 0,
    reason  TEXT NOT NULL DEFAULT '',
    ts      REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_emotion_ts ON emotion_events(ts DESC);
-- 回复风格的有效性（style.py）：按「这条回复有什么特征」统计被接住/被嫌的次数。
-- 不存原文，只存桶名和计数 —— 聚合统计才敢跨群长期累积。
CREATE TABLE IF NOT EXISTS style_stats (
    feature    TEXT PRIMARY KEY,
    hits       REAL NOT NULL DEFAULT 0,
    misses     REAL NOT NULL DEFAULT 0,
    updated_ts REAL NOT NULL DEFAULT 0
);
-- 「明天再问问他」这类跟进事项，由定时循环消费。
CREATE TABLE IF NOT EXISTS followups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    qq         TEXT NOT NULL DEFAULT '',
    session    TEXT NOT NULL DEFAULT '',
    due_ts     REAL NOT NULL,
    text       TEXT NOT NULL,
    done       INTEGER NOT NULL DEFAULT 0,
    created_ts REAL NOT NULL
);
-- 群友持仓/成交/备注（members.py）。数字和叙事分开：facts 存聊天，这里存可算账的结构。
CREATE TABLE IF NOT EXISTS member_positions (
    qq          TEXT NOT NULL,
    code        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    shares      REAL NOT NULL DEFAULT 0,
    cost        REAL NOT NULL DEFAULT 0,      -- 每股平均成本
    realized    REAL NOT NULL DEFAULT 0,      -- 已实现盈亏（累计）
    opened_ts   REAL NOT NULL DEFAULT 0,
    updated_ts  REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (qq, code)
);
CREATE TABLE IF NOT EXISTS member_trades (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    qq    TEXT NOT NULL,
    code  TEXT NOT NULL,
    name  TEXT NOT NULL DEFAULT '',
    side  TEXT NOT NULL,                      -- buy / sell
    price REAL NOT NULL,
    shares REAL NOT NULL,
    ts    REAL NOT NULL,
    note  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mt_qq ON member_trades(qq, ts DESC);
CREATE TABLE IF NOT EXISTS member_notes (
    qq         TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_ts REAL NOT NULL,
    PRIMARY KEY (qq, key)
);
-- 插件用的文本键值（生活循环的“今天赞过哪些 tid”这类小状态）。
CREATE TABLE IF NOT EXISTS plugin_kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
-- 群成员索引：给 `qq_group_lookup` 用，省得模型每次拉整张花名册自己扫。
-- 数据来源是**被动**的 —— 每条群消息的 sender 都带 uid/名片/职务，顺手 upsert 一行，零额外请求；
-- 只有查不到人或要全量数字时才拉一次花名册回填（group_sync 记着上次同步）。
-- 同样是惰性迁移：老库缺这两张表就就地补上，不动已有表里的任何一行。
CREATE TABLE IF NOT EXISTS group_members (
    group_id  TEXT NOT NULL,
    uid       TEXT NOT NULL,
    name      TEXT NOT NULL DEFAULT '',   -- 群名片优先，没名片用昵称
    role      TEXT NOT NULL DEFAULT '',   -- owner / admin / member
    join_time REAL NOT NULL DEFAULT 0,    -- 协议端给的是秒级 unix，这里原样存
    seen_ts   REAL NOT NULL DEFAULT 0,    -- 最后一次被动听到他说话
    PRIMARY KEY (group_id, uid)
);
CREATE INDEX IF NOT EXISTS idx_gm_group ON group_members(group_id);
CREATE TABLE IF NOT EXISTS group_sync (
    group_id TEXT PRIMARY KEY,
    ts       REAL NOT NULL,
    count    INTEGER NOT NULL DEFAULT 0
);
-- 跨平台统一身份（统一记忆用）：把各平台自己的 uid 映射到同一个规范 uid。
-- 典型用法：微信的 owner uid → p{OWNER_QQ}，这样 QQ 私聊和微信私聊共用一段历史。
-- 同样是惰性迁移：老库每次初始化都会补上这张表，不动已有表里的任何一行。
CREATE TABLE IF NOT EXISTS identity_aliases (
    channel_uid  TEXT PRIMARY KEY,
    canonical_uid TEXT NOT NULL,
    channel       TEXT NOT NULL DEFAULT '',
    updated_at    REAL NOT NULL
);
"""


class Profiles:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # -------- ① 规则层 --------

    def record(self, qq: int | str, name: str, text: str) -> None:
        """记一条事实。text 调用方负责裁剪（这里再兜一道 200 字）。"""
        text = (text or "").strip()[:200]
        if not text:
            return
        try:
            with self._conn() as c:
                c.execute(
                    "INSERT INTO facts(qq, name, ts, text) VALUES (?,?,?,?)",
                    (int(qq), (name or "")[:40], time.time(), text),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            # 档案是锦上添花，写不进去绝不能影响回复主流程
            print(f"[profiles] record 失败: {exc}")

    # -------- ② 提炼层 --------

    def pending_count(self, qq: int | str) -> int:
        """上次提炼之后新攒的 fact 条数。"""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT fact_mark FROM persona WHERE qq = ?", (int(qq),)
                ).fetchone()
                mark = row[0] if row else 0
                n = c.execute(
                    "SELECT COUNT(*) FROM facts WHERE qq = ? AND id > ?", (int(qq), mark)
                ).fetchone()[0]
                return int(n)
        except (sqlite3.Error, ValueError, TypeError):
            return 0

    def facts_since(self, qq: int | str, mark: int, limit: int = 40) -> list[str]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT text FROM facts WHERE qq = ? AND id > ? ORDER BY id LIMIT ?",
                    (int(qq), mark, limit),
                ).fetchall()
                return [r[0] for r in rows]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def get_persona(self, qq: int | str) -> str:
        """返回画像文本；没提炼过返回空串。"""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT text FROM persona WHERE qq = ?", (int(qq),)
                ).fetchone()
                return row[0] if row else ""
        except (sqlite3.Error, ValueError, TypeError):
            return ""

    def get_name(self, qq: int | str) -> str:
        """从画像或历史发言里查 QQ 号对应的昵称，查不到返回空串。"""
        try:
            q = int(qq)
            with self._conn() as c:
                row = c.execute("SELECT name FROM persona WHERE qq = ? AND name != ''", (q,)).fetchone()
                if row and row[0]:
                    return str(row[0])
                row = c.execute(
                    "SELECT name FROM facts WHERE qq = ? AND name != '' ORDER BY id DESC LIMIT 1", (q,)
                ).fetchone()
                return str(row[0]) if row and row[0] else ""
        except (sqlite3.Error, ValueError, TypeError):
            return ""

    def save_persona(self, qq: int | str, name: str, text: str) -> None:
        """存画像，fact_mark 推进到当前最大 fact id（旧账就算提炼过了）。"""
        text = (text or "").strip()
        if not text:
            return
        try:
            with self._conn() as c:
                max_id = c.execute("SELECT COALESCE(MAX(id), 0) FROM facts WHERE qq = ?", (int(qq),)).fetchone()[0]
                c.execute(
                    """INSERT INTO persona(qq, name, text, built_at, fact_mark)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(qq) DO UPDATE SET
                         name=excluded.name, text=excluded.text,
                         built_at=excluded.built_at, fact_mark=excluded.fact_mark""",
                    (int(qq), (name or "")[:40], text[:600], time.time(), max_id),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] save_persona 失败: {exc}")

    # -------- ③ 人格状态（§10.3） --------

    def get_persona_state(self, scope: str, ident: int | str) -> tuple[str, float, str] | None:
        """取 `(key, updated_at, source)`；没有就返回 None。失败一律当「没有」，不影响主流程。

        source 必须一起返回：`manual` 是用户自己用 /切换性格 定的，永不过期、
        优先级最高；`auto`/`vibe` 只是推断结果，不能冒充当用户偏好。
        """
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT key, updated_at, source FROM persona_state WHERE scope = ? AND ident = ?",
                    (str(scope), str(ident)),
                ).fetchone()
                return (row[0], float(row[1]), str(row[2] or "")) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def clear_persona_state(self, scope: str, ident: int | str) -> None:
        """删掉某个人/某个群的人格状态，回到「跟随全局默认 + 自动推断」。"""
        try:
            with self._conn() as c:
                c.execute(
                    "DELETE FROM persona_state WHERE scope = ? AND ident = ?",
                    (str(scope), str(ident)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] clear_persona_state 失败: {exc}")

    def set_persona_state(self, scope: str, ident: int | str, key: str, source: str = "") -> None:
        """记下「这个 scope+ident 用哪个人格」。同键覆盖，绝不碰 facts/persona 两表。"""
        key = (key or "").strip()
        if not key:
            return
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO persona_state(scope, ident, key, source, updated_at)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(scope, ident) DO UPDATE SET
                         key=excluded.key, source=excluded.source, updated_at=excluded.updated_at""",
                    (str(scope), str(ident), key, str(source or ""), time.time()),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] set_persona_state 失败: {exc}")

    def get_kv(self, key: str) -> str:
        try:
            with self._conn() as c:
                row = c.execute("SELECT value FROM plugin_kv WHERE key = ?", (str(key),)).fetchone()
                return str(row[0]) if row else ""
        except (sqlite3.Error, ValueError, TypeError):
            return ""

    def set_kv(self, key: str, value: str, now: float | None = None) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO plugin_kv(key, value, updated_at) VALUES (?,?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                      updated_at=excluded.updated_at""",
                    (str(key), str(value), time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def get_voice(self, qq: str) -> str:
        return self.get_kv(f"voice:{qq}") if qq else ""

    def set_voice(self, qq: str, character: str) -> None:
        if qq:
            self.set_kv(f"voice:{qq}", str(character or "").strip())

    def list_voices(self) -> list[tuple[str, str]]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT key, value FROM plugin_kv WHERE key LIKE 'voice:%' AND value != ''"
                ).fetchall()
                return [(str(r[0])[6:], str(r[1])) for r in rows]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    # -------- ⑤ 群友持仓 / 成交 / 备注（members.py） --------

    def get_position(self, qq: str, code: str) -> dict | None:
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT qq, code, name, shares, cost, realized, opened_ts, updated_ts "
                    "FROM member_positions WHERE qq = ? AND code = ?", (str(qq), str(code)),
                ).fetchone()
                return self._pos_row(row) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    @staticmethod
    def _pos_row(row) -> dict:
        return {
            "qq": str(row[0]), "code": str(row[1]), "name": str(row[2] or ""),
            "shares": float(row[3] or 0), "cost": float(row[4] or 0),
            "realized": float(row[5] or 0), "opened_ts": float(row[6] or 0),
            "updated_ts": float(row[7] or 0),
        }

    def positions(self, qq: str) -> list[dict]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT qq, code, name, shares, cost, realized, opened_ts, updated_ts "
                    "FROM member_positions WHERE qq = ? ORDER BY updated_ts DESC", (str(qq),),
                ).fetchall()
                return [self._pos_row(r) for r in rows]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def save_position(self, qq: str, code: str, name: str, shares: float,
                      cost: float, realized: float, opened_ts: float) -> None:
        now = time.time()
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO member_positions
                         (qq, code, name, shares, cost, realized, opened_ts, updated_ts)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(qq, code) DO UPDATE SET
                         name=excluded.name, shares=excluded.shares, cost=excluded.cost,
                         realized=excluded.realized, updated_ts=excluded.updated_ts""",
                    (str(qq), str(code), str(name or "")[:40], float(shares), float(cost),
                     float(realized), float(opened_ts or now), now),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] save_position 失败: {exc}")

    def add_trade(self, qq: str, code: str, name: str, side: str,
                  price: float, shares: float, note: str = "") -> int:
        try:
            with self._conn() as c:
                cur = c.execute(
                    """INSERT INTO member_trades(qq, code, name, side, price, shares, ts, note)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (str(qq), str(code), str(name or "")[:40], str(side),
                     float(price), float(shares), time.time(), str(note or "")[:200]),
                )
                return int(cur.lastrowid or 0)
        except (sqlite3.Error, ValueError, TypeError):
            return 0

    def recent_trades(self, qq: str, limit: int = 5) -> list[dict]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT code, name, side, price, shares, ts, note FROM member_trades "
                    "WHERE qq = ? ORDER BY ts DESC LIMIT ?", (str(qq), int(limit)),
                ).fetchall()
                return [
                    {"code": str(r[0]), "name": str(r[1] or ""), "side": str(r[2]),
                     "price": float(r[3] or 0), "shares": float(r[4] or 0),
                     "ts": float(r[5] or 0), "note": str(r[6] or "")}
                    for r in rows
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def get_member_note(self, qq: str, key: str) -> str:
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT value FROM member_notes WHERE qq = ? AND key = ?",
                    (str(qq), str(key)),
                ).fetchone()
                return str(row[0]) if row else ""
        except (sqlite3.Error, ValueError, TypeError):
            return ""

    def set_member_note(self, qq: str, key: str, value: str) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO member_notes(qq, key, value, updated_ts) VALUES (?,?,?,?)
                       ON CONFLICT(qq, key) DO UPDATE SET value=excluded.value,
                                                          updated_ts=excluded.updated_ts""",
                    (str(qq), str(key)[:40], str(value)[:300], time.time()),
                )
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def member_notes(self, qq: str) -> list[tuple[str, str]]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT key, value FROM member_notes WHERE qq = ? ORDER BY updated_ts DESC",
                    (str(qq),),
                ).fetchall()
                return [(str(r[0]), str(r[1])) for r in rows]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    # -------- ④ 生命状态（life.py） --------

    def get_life(self, key: str) -> tuple[float, float] | None:
        """取 `(value, updated_at)`；没有返回 None。"""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT value, updated_at FROM life_state WHERE key = ?", (str(key),)
                ).fetchone()
                return (float(row[0]), float(row[1])) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def set_life(self, key: str, value: float, now: float | None = None) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO life_state(key, value, updated_at) VALUES (?,?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                      updated_at=excluded.updated_at""",
                    (str(key), float(value), time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] set_life 失败: {exc}")

    def bump_life(self, key: str, delta: float, now: float | None = None) -> float:
        """原子加一个增量（用于“今天聊了几轮”这种计数），返回新值。"""
        now = time.time() if now is None else float(now)
        try:
            with self._conn() as c:
                row = c.execute("SELECT value FROM life_state WHERE key = ?", (str(key),)).fetchone()
                value = (float(row[0]) if row else 0.0) + float(delta)
                c.execute(
                    """INSERT INTO life_state(key, value, updated_at) VALUES (?,?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                      updated_at=excluded.updated_at""",
                    (str(key), value, now),
                )
                return value
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] bump_life 失败: {exc}")
            return 0.0

    def bump_relationship(self, qq: int | str, amount: float = 1.0,
                          now: float | None = None) -> None:
        """互动一次，熟悉度 +amount；last_ts 更新。衰减在读取时算，不写库。"""
        now = time.time() if now is None else float(now)
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO relationships(qq, familiarity, last_ts) VALUES (?,?,?)
                       ON CONFLICT(qq) DO UPDATE SET
                         familiarity = relationships.familiarity + excluded.familiarity,
                         last_ts = excluded.last_ts""",
                    (str(qq), float(amount), now),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] bump_relationship 失败: {exc}")

    def get_relationship(self, qq: int | str) -> dict | None:
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT familiarity, last_ts FROM relationships WHERE qq = ?", (str(qq),)
                ).fetchone()
                if not row:
                    return None
                return {"familiarity": float(row[0]), "last_ts": float(row[1])}
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def top_relationships(self, limit: int = 5) -> list[tuple[str, float, float]]:
        try:
            with self._conn() as c:
                return [
                    (str(r[0]), float(r[1]), float(r[2]))
                    for r in c.execute(
                        "SELECT qq, familiarity, last_ts FROM relationships "
                        "ORDER BY familiarity DESC LIMIT ?", (int(limit),)
                    ).fetchall()
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    # ---- 好感度（affinity.py）----

    # ---- 回复风格统计（style.py） ----

    def bump_style(self, feature: str, hit: bool, now: float | None = None,
                   weight: float = 1.0) -> None:
        """给某个特征记一次「被接住」或「被嫌」。列名只在本函数里二选一，不走用户输入。

        `weight` 按好感度给：熟人的反馈更能代表这个群，路人的一句「哈哈」不算数。
        """
        col = "hits" if hit else "misses"
        w = float(weight)
        try:
            with self._conn() as c:
                c.execute(
                    f"""INSERT INTO style_stats(feature, hits, misses, updated_ts)
                        VALUES (?,?,?,?)
                        ON CONFLICT(feature) DO UPDATE SET
                            {col} = {col} + ?,
                            updated_ts = ?""",
                    (str(feature), w if hit else 0.0, 0.0 if hit else w,
                     time.time() if now is None else float(now), w,
                     time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] bump_style 失败: {exc}")

    def style_rows(self, min_total: int = 0) -> list[dict]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    """SELECT feature, hits, misses, updated_ts FROM style_stats
                       WHERE hits + misses >= ?""",
                    (int(min_total),),
                ).fetchall()
                return [
                    {"feature": r[0], "hits": round(float(r[1]), 2),
                     "misses": round(float(r[2]), 2),
                     "total": round(float(r[1]) + float(r[2]), 2),
                     "updated_ts": float(r[3])}
                    for r in rows
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def top_affinity(self, limit: int = 5, ascending: bool = False) -> list[tuple[str, float]]:
        """好感排行（复盘用）：默认从高到低，ascending=True 取最低的几个。"""
        order = "ASC" if ascending else "DESC"
        try:
            with self._conn() as c:
                rows = c.execute(
                    f"SELECT qq, score FROM affinity ORDER BY score {order} LIMIT ?",
                    (int(limit),),
                ).fetchall()
                return [(str(r[0]), round(float(r[1]), 1)) for r in rows]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def voice_new_since(self, ts: float) -> int:
        """某时间点之后攒了多少条语料（复盘用，只看数量不取内容）。"""
        try:
            with self._conn() as c:
                return int(c.execute(
                    "SELECT COUNT(*) FROM voice_samples WHERE ts >= ?", (float(ts),)
                ).fetchone()[0])
        except (sqlite3.Error, ValueError, TypeError):
            return 0

    # ---- 短期情绪（emotion.py） ----

    def get_emotion(self, key: str) -> tuple[float, float] | None:
        """取 (value, updated_at)；没有返回 None。"""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT value, updated_at FROM emotion_state WHERE key = ?", (str(key),)
                ).fetchone()
                return (float(row[0]), float(row[1])) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def set_emotion(self, key: str, value: float, now: float | None = None) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO emotion_state(key, value, updated_at) VALUES (?,?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                      updated_at=excluded.updated_at""",
                    (str(key), float(value), time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] set_emotion 失败: {exc}")

    def add_emotion_event(self, qq: str, kind: str, dv: float, da: float,
                          reason: str = "", now: float | None = None) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO emotion_events(qq, kind, dv, da, reason, ts)
                       VALUES (?,?,?,?,?,?)""",
                    (str(qq), str(kind), float(dv), float(da), str(reason)[:120],
                     time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] add_emotion_event 失败: {exc}")

    def emotion_events(self, since: float, limit: int = 12) -> list[dict]:
        """最近的事件，新的在前。只用来让模型知道「为什么」，不参与算分。"""
        try:
            with self._conn() as c:
                rows = c.execute(
                    """SELECT qq, kind, dv, da, reason, ts FROM emotion_events
                       WHERE ts >= ? ORDER BY ts DESC LIMIT ?""",
                    (float(since), int(limit)),
                ).fetchall()
                return [
                    {"qq": r[0], "kind": r[1], "dv": r[2], "da": r[3],
                     "reason": r[4], "ts": r[5]}
                    for r in rows
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def prune_emotion_events(self, before: float) -> None:
        try:
            with self._conn() as c:
                c.execute("DELETE FROM emotion_events WHERE ts < ?", (float(before),))
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] prune_emotion_events 失败: {exc}")
    def get_affinity(self, qq: int | str) -> dict | None:
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT score, reason, delta, updated_ts FROM affinity WHERE qq = ?",
                    (str(qq),),
                ).fetchone()
                if not row:
                    return None
                return {
                    "score": float(row[0]),
                    "reason": str(row[1] or ""),
                    "delta": float(row[2] or 0),
                    "updated_ts": float(row[3] or 0),
                }
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def set_affinity(self, qq: int | str, score: float, reason: str = "",
                     delta: float = 0.0, now: float | None = None) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO affinity(qq, score, reason, delta, updated_ts)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(qq) DO UPDATE SET score=excluded.score,
                                                     reason=excluded.reason,
                                                     delta=excluded.delta,
                                                     updated_ts=excluded.updated_ts""",
                    (str(qq), float(score), str(reason)[:60], float(delta),
                     time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] set_affinity 失败: {exc}")

    # ---- 语气语料（voice.py）----

    def add_voice(self, text: str, source: str = "", tags: str = "",
                  weight: float = 1.0, now: float | None = None) -> None:
        """入库一条语料；重复的句子累加权重（封顶 5，防止一句话被反复喂成口头禅）。"""
        text = str(text or "").strip()
        if not text:
            return
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO voice_samples(text, source, tags, weight, uses, ts, last_used)
                       VALUES (?,?,?,?,0,?,0)
                       ON CONFLICT(text) DO UPDATE SET
                         weight = MIN(5.0, voice_samples.weight + excluded.weight),
                         tags = CASE WHEN excluded.tags != '' THEN excluded.tags ELSE voice_samples.tags END""",
                    (text, str(source)[:20], str(tags)[:40], float(weight),
                     time.time() if now is None else float(now)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] add_voice 失败: {exc}")

    def bump_voice(self, text: str, delta: float) -> None:
        """被接话/被嫌：只动已存在的语料，不凭空造新句子。"""
        try:
            with self._conn() as c:
                c.execute(
                    "UPDATE voice_samples SET weight = MAX(0.1, MIN(5.0, weight + ?)) WHERE text = ?",
                    (float(delta), str(text or "").strip()),
                )
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def voice_pool(self, limit: int = 400) -> list[dict]:
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT id, text, source, tags, weight, uses, last_used FROM voice_samples "
                    "ORDER BY weight DESC, last_used DESC, id DESC LIMIT ?", (int(limit),)
                ).fetchall()
                return [
                    {"id": int(r[0]), "text": str(r[1]), "source": str(r[2]), "tags": str(r[3]),
                     "weight": float(r[4]), "uses": int(r[5]), "last_used": float(r[6] or 0)}
                    for r in rows
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def mark_voice_used(self, ids: list[int], now: float | None = None) -> None:
        ids = [int(i) for i in ids if i]
        if not ids:
            return
        now = time.time() if now is None else float(now)
        try:
            with self._conn() as c:
                c.executemany(
                    "UPDATE voice_samples SET uses = uses + 1, last_used = ? WHERE id = ?",
                    [(now, i) for i in ids],
                )
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def voice_count(self) -> int:
        try:
            with self._conn() as c:
                return int(c.execute("SELECT COUNT(*) FROM voice_samples").fetchone()[0])
        except (sqlite3.Error, ValueError, TypeError):
            return 0

    def prune_voice(self, keep: int = 800) -> None:
        """只留权重最高的 keep 条：语料是越攒越像，不是越多越像。"""
        try:
            with self._conn() as c:
                c.execute(
                    "DELETE FROM voice_samples WHERE id NOT IN ("
                    " SELECT id FROM voice_samples ORDER BY weight DESC, last_used DESC, id DESC LIMIT ?"
                    ")", (int(keep),)
                )
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def add_followup(self, qq: str, session: str, due_ts: float, text: str) -> int:
        try:
            with self._conn() as c:
                cur = c.execute(
                    """INSERT INTO followups(qq, session, due_ts, text, done, created_ts)
                       VALUES (?,?,?,?,0,?)""",
                    (str(qq), str(session), float(due_ts), str(text)[:300], time.time()),
                )
                return int(cur.lastrowid or 0)
        except (sqlite3.Error, ValueError, TypeError):
            return 0

    def due_followups(self, now: float | None = None, limit: int = 5) -> list[dict]:
        now = time.time() if now is None else float(now)
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT id, qq, session, due_ts, text FROM followups "
                    "WHERE done = 0 AND due_ts <= ? ORDER BY due_ts LIMIT ?",
                    (now, int(limit)),
                ).fetchall()
                return [
                    {"id": int(r[0]), "qq": str(r[1]), "session": str(r[2]),
                     "due_ts": float(r[3]), "text": str(r[4])}
                    for r in rows
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def mark_followup(self, fid: int) -> None:
        try:
            with self._conn() as c:
                c.execute("UPDATE followups SET done = 1 WHERE id = ?", (int(fid),))
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def pending_mark(self, qq: int | str) -> int:
        """当前该从哪条 fact 往后提炼（persona 里记的 mark，没有就是 0）。"""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT fact_mark FROM persona WHERE qq = ?", (int(qq),)
                ).fetchone()
                return row[0] if row else 0
        except (sqlite3.Error, ValueError, TypeError):
            return 0

    # -------- ③ 群成员索引（给 qq_group_lookup 用）--------
    # 一律「空值不覆盖已有值」：被动听到的是名片+职务，全量回填多带入群时间；
    # 两条路互相补，谁都不能把对方写好的字段抹成空。职务是例外 —— 新值非空就一定覆盖，
    # 否则「刚被撤的管理员」会一直挂着 admin。

    def upsert_member(
        self, group_id: str | int, uid: str | int, name: str = "", role: str = "",
        join_time: float = 0, seen_ts: float = 0,
    ) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO group_members(group_id, uid, name, role, join_time, seen_ts)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(group_id, uid) DO UPDATE SET
                         name = CASE WHEN excluded.name != '' THEN excluded.name
                                     ELSE group_members.name END,
                         role = CASE WHEN excluded.role != '' THEN excluded.role
                                     ELSE group_members.role END,
                         join_time = CASE WHEN excluded.join_time > 0 THEN excluded.join_time
                                          ELSE group_members.join_time END,
                         seen_ts = MAX(group_members.seen_ts, excluded.seen_ts)""",
                    (str(group_id), str(uid), (name or "").strip()[:40],
                     (role or "").strip()[:10], float(join_time or 0), float(seen_ts or 0)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] upsert_member 失败: {exc}")

    def _rows(self, sql: str, params: tuple, limit: int) -> list[dict]:
        try:
            with self._conn() as c:
                return [
                    {"uid": r[0], "name": r[1], "role": r[2],
                     "join_time": float(r[3] or 0), "seen_ts": float(r[4] or 0)}
                    for r in c.execute(sql, params + (int(limit),)).fetchall()
                ]
        except (sqlite3.Error, ValueError, TypeError):
            return []

    _SELECT = ("SELECT uid, name, role, join_time, seen_ts FROM group_members WHERE ")

    def member_of(self, group_id: str | int, uid: str | int) -> dict | None:
        rows = self._rows(self._SELECT + "group_id = ? AND uid = ? ORDER BY uid LIMIT ?",
                          (str(group_id), str(uid)), 1)
        return rows[0] if rows else None

    def search_members(self, group_id: str | int, keyword: str, limit: int = 8) -> list[dict]:
        """按名片/昵称模糊找人。`%` 和 `_` 是 LIKE 的通配符，得先转义掉再拼。"""
        kw = (keyword or "").strip()[:40]
        if not kw:
            return []
        esc = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return self._rows(self._SELECT + "group_id = ? AND name LIKE ? ESCAPE '\\' ORDER BY seen_ts DESC LIMIT ?",
                          (str(group_id), f"%{esc}%"), limit)

    def members_by_role(self, group_id: str | int, role: str, limit: int = 30) -> list[dict]:
        role = (role or "").strip()[:10]
        if role not in ("owner", "admin", "member"):
            return []
        return self._rows(self._SELECT + "group_id = ? AND role = ? ORDER BY seen_ts DESC LIMIT ?",
                          (str(group_id), role), limit)

    def all_members(self, group_id: str | int, limit: int = 500) -> list[dict]:
        """整份索引（只在本地筛选用，不会原样灌给模型 —— 调用方自己截）。

        有了它，`qq_group_lookup` 里「读索引」和「刚拉完全量」两条路可以共用同一套
        过滤代码；否则每种查询都要写一遍「索引有就用、没有就用刚拉的那份」的判断。
        """
        return self._rows(self._SELECT + "group_id = ? ORDER BY role, seen_ts DESC LIMIT ?",
                          (str(group_id),), limit)

    def group_roster_stats(self, group_id: str | int, limit: int = 30) -> dict:
        """群概况：索引里有多少人、群主是谁、管理员名单。"""
        gid = str(group_id)
        out = {"total": 0, "owner": [], "admins": [], "synced_at": 0.0, "sync_count": 0}
        try:
            with self._conn() as c:
                out["total"] = int(c.execute(
                    "SELECT COUNT(*) FROM group_members WHERE group_id = ?", (gid,)
                ).fetchone()[0])
                row = c.execute(
                    "SELECT ts, count FROM group_sync WHERE group_id = ?", (gid,)
                ).fetchone()
                if row:
                    out["synced_at"], out["sync_count"] = float(row[0]), int(row[1])
        except (sqlite3.Error, ValueError, TypeError):
            pass
        out["owner"] = self.members_by_role(gid, "owner", 1)
        out["admins"] = self.members_by_role(gid, "admin", limit)
        return out

    def note_group_sync(self, group_id: str | int, count: int) -> None:
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO group_sync(group_id, ts, count) VALUES (?,?,?)
                       ON CONFLICT(group_id) DO UPDATE SET ts=excluded.ts, count=excluded.count""",
                    (str(group_id), time.time(), int(count)),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] note_group_sync 失败: {exc}")

    def last_group_sync(self, group_id: str | int) -> float:
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT ts FROM group_sync WHERE group_id = ?", (str(group_id),)
                ).fetchone()
                return float(row[0]) if row else 0.0
        except (sqlite3.Error, ValueError, TypeError):
            return 0.0

    # -------- 跨平台统一身份 --------

    def bind_identity(self, channel_uid: str, canonical_uid: str, channel: str = "") -> None:
        """把一个平台上的 uid 绑定到规范 uid（同一段记忆/同一份档案）。

        重复绑定同一个 channel_uid 会覆盖旧映射（换号、纠正误绑），updated_at 记最后
        一次绑定时间。写失败不能影响回复主流程，和本文件其他方法一样吞掉异常。
        """
        uid = str(channel_uid or "").strip()
        canonical = str(canonical_uid or "").strip()
        if not uid or not canonical:
            return
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO identity_aliases(channel_uid, canonical_uid, channel, updated_at)
                       VALUES (?,?,?,?)
                       ON CONFLICT(channel_uid) DO UPDATE SET
                         canonical_uid = excluded.canonical_uid,
                         channel = excluded.channel,
                         updated_at = excluded.updated_at""",
                    (uid, canonical, str(channel or ""), time.time()),
                )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            print(f"[profiles] bind_identity 失败: {exc}")

    def resolve_canonical_uid(self, uid: str) -> str:
        """查到的规范 uid；没绑定/出错时原样返回 `str(uid)`。"""
        key = str(uid or "")
        if not key:
            return ""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT canonical_uid FROM identity_aliases WHERE channel_uid = ?", (key,)
                ).fetchone()
                return str(row[0]) if row and row[0] else key
        except (sqlite3.Error, ValueError, TypeError):
            return key
