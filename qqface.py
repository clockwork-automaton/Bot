"""QQ 原生表情：小黄脸（face 段）与超级表情（mface 段）。

两件事放一个文件，因为它们的**入口是同一个**（模型在回复里写 `[face:偷笑]` /
`[mface:流泪]`），拆两个模块只会让调用方多绕一层。

## 小黄脸
名字 → id 的权威来源是协议端的系统表情目录，我用 `scripts/gen_qq_faces.py` 把它
压成 `data/qq_faces.json`（154 条）提交进仓库 —— 硬编码在代码里会随 QQ 版本漂移，
运行时去读协议端目录又要求那颗树在原地。发送就是 `{"type":"face","data":{"id":"14"}}`，
协议端接 `faceId` 整数校验，所以 id 必须是**表里的数字**，编不出来。

## 超级表情
协议端要求 `emoji_id`（32 位十六进制）+ `emoji_package_id` + `key` 三样齐了才发得出去，
而这三样**没有公开接口能查**：它们只出现在「别人发来的那条商城表情」里。
所以这里的策略是**见面就记**：收到超级表情时（协议端把它转成带 `emoji_id` 的 image 段）
把三样存进 `qqface.db`，以后就能原样再发。
换句话说：**没收到过的超级表情发不了**，这不是没做完，是协议本身就这么设计的。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

from config import BASE_DIR

log = logging.getLogger("qqface")

_DEFAULT_CATALOG = "data/qq_faces.json"
_DEFAULT_DB = "qqface.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mfaces (
    name       TEXT PRIMARY KEY,
    emoji_id   TEXT NOT NULL,
    package_id INTEGER NOT NULL DEFAULT 0,
    emoji_key  TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',
    seen       INTEGER NOT NULL DEFAULT 1,
    ts         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mfaces_ts ON mfaces(ts);
"""


def _norm(token: str) -> str:
    """把模型写的名字收成干净形态：`[表情/偷笑]` / `/偷笑` / `偷笑 ` → `偷笑`。"""
    s = str(token or "").strip()
    s = s.strip("[]【】()（）")
    s = s.lstrip("/").strip()
    if s.startswith("表情"):
        s = s[2:].lstrip("/:：").strip()
    return s


class FaceBook:
    """小黄脸名字↔id 的查表器（按文件 mtime 缓存，改表不用重启）。"""

    def __init__(self, path: str | Path = _DEFAULT_CATALOG):
        self._path = Path(path)
        if not self._path.is_absolute():
            self._path = BASE_DIR / self._path
        self._mtime = 0.0
        self._by_name: dict[str, int] = {}
        self._by_id: dict[int, str] = {}
        self._super: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            # 表不在不是致命错误：小黄脸发不出去而已，聊天照常。只在启动时说一次。
            log.warning("没有小黄脸映射表（%s），[face:名字] 会被忽略", self._path)
            return
        if mtime == self._mtime:
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            faces = {str(k): int(v) for k, v in (data.get("faces") or {}).items()}
            self._super = {str(k): dict(v) for k, v in (data.get("super") or {}).items()}
        except (OSError, ValueError, TypeError) as exc:
            log.warning("小黄脸映射表读不了（%s）：%s", self._path, exc)
            return
        self._by_name = faces
        self._by_id = {v: k for k, v in faces.items()}
        self._mtime = mtime
        log.info("已载入 QQ 表情表：小黄脸 %d 个、超级表情目录 %d 个",
                 len(self._by_name), len(self._super))

    def face_id(self, token: str) -> int | None:
        """名字或 id → face id。认不出来返回 None（调用方丢这一段，不发给协议端）。"""
        self._load()
        raw = _norm(token)
        if not raw:
            return None
        if raw.isdigit():
            return int(raw) if int(raw) in self._by_id else None
        if raw in self._by_name:
            return self._by_name[raw]
        # 包含匹配：模型可能写「偷笑的」或者「/偷笑」没剥干净。只在**唯一命中**时才认，
        # 否则「笑」会同时命中 偷笑/坏笑/狂笑/笑哭，猜错比不猜更糟。
        hits = [(n, i) for n, i in self._by_name.items() if raw in n or n in raw]
        if len(hits) == 1:
            return hits[0][1]
        if len(hits) > 1:
            log.info("表情名「%s」匹配到多个（%s），不猜；用确切名字或编号",
                     raw, "、".join(n for n, _ in hits[:4]))
        return None

    def face_name(self, face_id: int | str) -> str | None:
        """id → 名字，用来把收到的 `[表情14]` 说成「微笑」。"""
        self._load()
        try:
            return self._by_id.get(int(face_id))
        except (TypeError, ValueError):
            return None

    def super_names(self) -> list[str]:
        self._load()
        return sorted(self._super)


class MfaceStore:
    """见过的超级表情：名字 + emoji_id + package_id + key，够再发一次就行。"""

    def __init__(self, db_path: str | Path = _DEFAULT_DB):
        self._path = Path(db_path)
        if not self._path.is_absolute():
            self._path = BASE_DIR / self._path
        conn = sqlite3.connect(self._path)
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def remember(self, seg: dict) -> str | None:
        """收到一条超级表情就记下来。返回存下的名字（没存返回 None）。

        `key` 是会过期的 —— 拿旧 key 重发可能被协议端拒。所以同名的记录**每次收到都覆盖**
        （最新的 key 最可能有效），而不是只留第一次见到的。
        """
        emoji_id = str(seg.get("emoji_id") or "").strip()
        if not emoji_id:
            return None
        summary = _norm(seg.get("summary") or "")
        # summary 通常是「[流泪]」，协议端在 text 里也带这层括号；没有就用 id 前 8 位顶着，
        # 至少能发出来，名字不好看也比丢掉强。
        name = summary or f"表情{emoji_id[:8]}"
        try:
            package_id = int(seg.get("emoji_package_id") or 0)
        except (TypeError, ValueError):
            package_id = 0
        conn = sqlite3.connect(self._path)
        try:
            conn.execute(
                """INSERT INTO mfaces(name, emoji_id, package_id, emoji_key, summary, seen, ts)
                   VALUES (?,?,?,?,?,1,?)
                   ON CONFLICT(name) DO UPDATE SET
                       emoji_id = excluded.emoji_id,
                       package_id = excluded.package_id,
                       emoji_key = excluded.emoji_key,
                       summary = excluded.summary,
                       seen = mfaces.seen + 1,
                       ts = excluded.ts""",
                (name, emoji_id, package_id, str(seg.get("key") or ""), summary, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        return name

    def pick(self, token: str) -> dict | None:
        raw = _norm(token)
        if not raw:
            return None
        conn = sqlite3.connect(self._path)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM mfaces WHERE name = ?", (raw,)).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM mfaces WHERE name LIKE ? LIMIT 1",
                                   (f"%{raw}%",)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "emoji_id": row["emoji_id"],
            "emoji_package_id": row["package_id"],
            "key": row["emoji_key"],
            "summary": row["summary"] or row["name"],
        }

    def names(self) -> list[str]:
        conn = sqlite3.connect(self._path)
        try:
            return [r[0] for r in conn.execute("SELECT name FROM mfaces ORDER BY ts DESC")]
        finally:
            conn.close()


class QQFace:
    """门面：bot 只跟这个对象打交道，内部两套存储各有各的键。"""

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or {}
        self.enable = bool(cfg.get("enable", True))
        self.book = FaceBook(cfg.get("catalog") or _DEFAULT_CATALOG)
        self.mfaces = MfaceStore(cfg.get("db_path") or _DEFAULT_DB)

    # ---- 发送侧 ----
    def face_id(self, token: str) -> int | None:
        return self.book.face_id(token) if self.enable else None

    def mface(self, token: str) -> dict | None:
        return self.mfaces.pick(token) if self.enable else None

    # ---- 接收侧 ----
    def face_name(self, face_id) -> str | None:
        return self.book.face_name(face_id) if self.enable else None

    def remember(self, seg: dict) -> str | None:
        if not self.enable:
            return None
        try:
            return self.mfaces.remember(seg)
        except Exception as exc:      # 存不下不影响这条消息继续处理
            log.warning("超级表情没存进库：%s", exc)
            return None

    def mface_names(self) -> list[str]:
        try:
            return self.mfaces.names() if self.enable else []
        except Exception:
            return []
