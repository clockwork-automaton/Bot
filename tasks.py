r"""任务台账：谁在什么时候派了什么活、现在还在跑吗、结果是什么。

为什么要搬出内存
----------------
`_task_busy`、`bot._native_runs`、`_subagent_pending` 这些都是进程内的东西 ——
bot 一重启，"正在跑的活"和"结果该回给谁"就一起没了，只能靠人肉去问。台账落在
`logs/tasks.db`，**进程外也读得到**，所以：

- 重启后还能看见"上一条活停在什么状态"（不会假装它完成了）；
- 外部 watchdog（`scripts/watchdog.py`）能判断"这条 running 是不是根本没在动"，
  而不是只能看端口通不通；
- 日报能自己汇总今天干了什么，不用人去翻日志。

和 journal.py 一样的纪律：**台账坏了不能影响聊天**。所有公开方法吞掉异常、
只记一条 warning，返回值退化成 None / 空列表。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

log = logging.getLogger("selfbot.tasks")

DEFAULT_DB = "logs/tasks.db"
DEFAULT_TIMEOUT = 900.0          # 15 分钟没动静就当这条跑飞了
MAX_ROWS = 500                   # 台账是给人翻的，不是历史档案
MAX_GOAL = 200
MAX_DIGEST = 400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT '',
  session TEXT NOT NULL DEFAULT '',
  uid TEXT NOT NULL DEFAULT '',
  goal TEXT NOT NULL DEFAULT '',
  engine TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'running',
  started REAL NOT NULL,
  finished REAL,
  timeout REAL,
  pid INTEGER,
  log_path TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, started DESC);
"""

# 只有这几个状态；写进去的值不在里面会被退成 running，免得台账里出现没人认识的词
STATUSES = ("running", "done", "failed", "needs_confirm")


class TaskLedger:
    """一张表，谁派活谁 begin，跑完 finish。读侧（watchdog / /tasks）只查不改。"""

    def __init__(self, cfg: dict[str, Any] | None = None, base_dir: str | Path = "."):
        cfg = cfg or {}
        self.enable = bool(cfg.get("enable", True))
        raw = str(cfg.get("db_path") or DEFAULT_DB)
        p = Path(raw).expanduser()
        self.db_path = p if p.is_absolute() else Path(base_dir) / p
        self.default_timeout = float(cfg.get("timeout") or DEFAULT_TIMEOUT)
        self.max_rows = max(50, int(cfg.get("max_rows") or MAX_ROWS))
        self.broken = ""          # 第一次出错的原因，让 /tasks 能说实话

    # ---------------- 写 ----------------

    def begin(self, kind: str, *, goal: str, session: str = "", uid: str = "",
              engine: str = "", origin: str = "", timeout: float | None = None,
              pid: int | None = None, log_path: str = "") -> int | None:
        """登记一条开跑的活，返回行号；台账坏了返回 None（调用方照样干活）。"""
        if not self.enable:
            return None
        try:
            with self._db() as c:
                cur = c.execute(
                    "INSERT INTO tasks(kind,origin,session,uid,goal,engine,status,started,timeout,pid,log_path)"
                    " VALUES(?,?,?,?,?,?, 'running', ?,?,?,?)",
                    (str(kind or "task")[:32], str(origin or "")[:16], str(session or "")[:32],
                     str(uid or "")[:32], str(goal or "")[:MAX_GOAL], str(engine or "")[:32],
                     time.time(), float(timeout) if timeout else self.default_timeout,
                     int(pid) if pid else None, str(log_path or "")[:200]),
                )
                self._prune(c)
                return int(cur.lastrowid or 0) or None
        except Exception as exc:
            self._note(exc, "begin")
            return None

    def finish(self, task_id: int | None, status: str = "done", *,
               digest: str = "", error: str = "") -> None:
        if not task_id or not self.enable:
            return
        st = status if status in STATUSES else "failed"
        try:
            with self._db() as c:
                c.execute(
                    "UPDATE tasks SET status=?, finished=?, digest=?, error=? WHERE id=?",
                    (st, time.time(), str(digest or "")[:MAX_DIGEST], str(error or "")[:200], int(task_id)),
                )
        except Exception as exc:
            self._note(exc, "finish")

    def set_pid(self, task_id: int | None, pid: int | None, *, log_path: str = "") -> None:
        """CLI 那类活是起了子进程才知道 pid 的，所以补写一次。"""
        if not task_id or not self.enable or not pid:
            return
        try:
            with self._db() as c:
                c.execute("UPDATE tasks SET pid=?, log_path=CASE WHEN ?='' THEN log_path ELSE ? END WHERE id=?",
                          (int(pid), str(log_path or ""), str(log_path or ""), int(task_id)))
        except Exception as exc:
            self._note(exc, "set_pid")

    def reap_stale(self, *, now: float | None = None) -> list[int]:
        """把"还挂着 running 但其实没在动"的行判死：超时，或者记录的 pid 已经没了。

        这是 watchdog 的眼睛 —— 没有它，进程崩在半路会留下一堆永远 running 的僵尸，
        看的人只会以为"还在跑"。
        """
        if not self.enable:
            return []
        now = now if now is not None else time.time()
        try:
            rows = self.running()
            dead: list[int] = []
            for r in rows:
                why = ""
                started = float(r.get("started") or 0)
                limit = float(r.get("timeout") or self.default_timeout)
                pid = r.get("pid")
                if pid and not Path(f"/proc/{int(pid)}").exists():
                    why = f"进程 {pid} 已经不在了"
                elif started and now - started > limit:
                    why = f"超过 {limit:g}s 没回话"
                if why:
                    self.finish(r.get("id"), "failed", error=f"台账判死：{why}")
                    dead.append(int(r.get("id") or 0))
            return dead
        except Exception as exc:
            self._note(exc, "reap_stale")
            return []

    # ---------------- 读 ----------------

    def _conn(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        first = not self.db_path.exists()
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass        # 有些文件系统不支持 WAL，不影响用
        if first:
            conn.executescript(_SCHEMA)
        else:
            conn.execute(_SCHEMA.split("CREATE INDEX")[0])   # 老库补建表（幂等）
        return conn

    @contextmanager
    def _db(self):
        """sqlite 的 `with conn` 只管事务、**不关连接**；台账是长驻进程里反复开的，
        不关就是每次查询泄一个句柄。"""
        conn = self._conn()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _rows(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        if not self.enable or not self.db_path.exists():
            return []
        try:
            with self._db() as c:
                return [{k: r[k] for k in r.keys()} for r in c.execute(sql, args)]
        except Exception as exc:
            self._note(exc, "query")
            return []

    def running(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM tasks WHERE status='running' ORDER BY started ASC LIMIT 50")

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        n = max(1, min(100, int(limit)))
        return self._rows("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (n,))

    def since(self, ts: float, limit: int = 100) -> list[dict[str, Any]]:
        """今天（或指定时刻）之后的所有活，日报用。"""
        n = max(1, min(500, int(limit)))
        return self._rows("SELECT * FROM tasks WHERE started>=? ORDER BY id ASC LIMIT ?", (float(ts), n))

    def stats(self) -> dict[str, int]:
        out = {"running": 0, "done": 0, "failed": 0, "needs_confirm": 0}
        for r in self._rows("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"):
            if r.get("status") in out:
                out[str(r["status"])] = int(r.get("n") or 0)
        return out

    # ---------------- 内部 ----------------

    def _prune(self, c: sqlite3.Connection) -> None:
        """只留最近 max_rows 条。跑在 begin 里，所以台账不会无限长。"""
        c.execute(
            "DELETE FROM tasks WHERE id NOT IN (SELECT id FROM tasks ORDER BY id DESC LIMIT ?)",
            (self.max_rows,),
        )

    def _note(self, exc: Exception, where: str) -> None:
        self.broken = f"{type(exc).__name__}: {exc}"
        log.warning("任务台账 %s 失败（不影响聊天）：%s", where, exc)
