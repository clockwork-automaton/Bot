"""按天追加的「小本子」：记下时间、想干什么、报了什么错。

为什么不用普通日志：`logs/bot-stdout.log` 是给进程看的，终端一关、日志一滚，
出错现场就没了。这里给**人**留一份能事后翻的记录：一天一个文件、一行一件事，
格式固定、直接 `tail`/`grep` 就能看。

    logs/journal/2026-10-22.log
    2026-10-22 11:55:01 [onebot] 想干=fetch_ptt_text 错误=status=failed retcode=-1 详情=不支持该动作

写入失败只记一条 warning，绝不让「记日志」把主流程带崩。
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("selfbot.journal")


def _flat(value: Any, limit: int) -> str:
    """一行一条：换行/连续空白压平，超长截断。"""
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = " ".join(text.split())
    return text[:limit]


class Journal:
    def __init__(self, cfg: dict[str, Any] | None = None, base_dir: str | Path | None = None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enable", True))
        self.max_chars = max(80, int(cfg.get("max_chars", 500) or 500))
        raw = Path(str(cfg.get("dir") or "logs/journal")).expanduser()
        if not raw.is_absolute():
            raw = Path(base_dir or Path(__file__).resolve().parent) / raw
        self.dir = raw
        self._lock = threading.Lock()
        if self.enabled:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                log.warning("小本子目录建不了（%s）：%s", self.dir, exc)
                self.enabled = False

    def record(
        self,
        category: str,
        *,
        intent: str = "",
        error: str = "",
        detail: str = "",
        **fields: Any,
    ) -> None:
        """追加一条记录。category 是来源（voice/send/tool/llm/onebot/subagent...）。"""
        if not self.enabled:
            return
        try:
            now = time.localtime()
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", now)
            day = time.strftime("%Y-%m-%d", now)
            parts = [stamp, f"[{_flat(category, 32)}]"]
            if intent:
                parts.append("想干=" + _flat(intent, self.max_chars))
            if error:
                parts.append("错误=" + _flat(error, self.max_chars))
            if detail:
                parts.append("详情=" + _flat(detail, self.max_chars))
            for key, value in fields.items():
                if value is None or value == "":
                    continue
                parts.append(f"{_flat(key, 32)}=" + _flat(value, self.max_chars))
            line = " ".join(parts) + "\n"
            path = self.dir / f"{day}.log"
            # 追加写：一次 write 一行，加锁避免多任务写串
            with self._lock:
                with open(path, "a", encoding="utf-8") as fp:
                    fp.write(line)
        except Exception as exc:
            log.warning("写小本子失败：%s", exc)
