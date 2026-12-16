"""好友申请处理记录：防重复 + 审计 + 每日名额。

为什么单独一个库：好友申请是**一次性事件**，同一条 flag 可能因为协议端重连被
重复投递；不记下来就会反复问模型、反复点通过/拒绝。库很小，只追加。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    flag     TEXT PRIMARY KEY,
    user_id  TEXT NOT NULL DEFAULT '',
    nick     TEXT NOT NULL DEFAULT '',
    comment  TEXT NOT NULL DEFAULT '',
    accept   INTEGER NOT NULL DEFAULT 0,
    reason   TEXT NOT NULL DEFAULT '',
    ts       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
"""


class FriendRequestStore:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def seen(self, key: str) -> bool:
        with self._conn() as c:
            return c.execute("SELECT 1 FROM requests WHERE flag = ?", (str(key),)).fetchone() is not None

    def mark(self, key: str, user_id: str, nick: str, comment: str,
             accept: bool, reason: str) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO requests"
                " (flag, user_id, nick, comment, accept, reason, ts) VALUES (?,?,?,?,?,?,?)",
                (str(key), str(user_id), str(nick)[:60], str(comment)[:300],
                 1 if accept else 0, str(reason)[:120], time.time()),
            )

    def count_today(self) -> int:
        start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        with self._conn() as c:
            return int(c.execute(
                "SELECT COUNT(*) FROM requests WHERE ts >= ?", (start,)
            ).fetchone()[0])
