#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""evolve.py — 让它自己攒「经验」，但每一版都可看、可回滚、有限幅。

为什么不是「自动改人设」：人设是它的人格底线，让模型自己去改，几次之后就漂成
另一个人了。这里只让它写**一份短笔记**（最多 3 行），内容限死在两件事上：

  1. 这个群怎么说话（口癖、句长、什么梗接得住）；
  2. 它自己该改什么（太啰嗦 / 太爱解释 / 老抢话）。

**不写**对人的评价、不写价值观、不碰政治宗教地域外貌 —— 写完还要过一遍黑名单。

存两处：
  - `data/self/YYYYmmdd-HHMM.md`：每一版都留档，最多 `keep` 份，可以回滚；
  - `profiles.db` 的 `plugin_kv`：当前生效的那一版（`evolve:current`）。

节奏：默认 7 天一次，而且**语料真的长了**才跑 —— 没新材料就重写一遍，只会
把上一版的好句子挤掉。
"""

from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any, Callable

# 写到笔记里就不该出现的东西：立场、身份、外貌贬损。宁可少写一句。
_BANNED = (
    "政治", "政府", "共产", "宗教", "民族", "地域", "外地人", "农村人",
    "女权", "男权", "娘炮", "gay", "丑", "胖", "骚", "贱", "傻逼", "废物",
)

_SYSTEM = (
    "你在给自己写一份「这个群的相处经验」。只写两件事：\n"
    "1) 这个群的人怎么说话（口癖、句长、什么梗接得住、什么话容易冷场）；\n"
    "2) 你自己该改什么（太啰嗦、太爱解释、老抢话、太客气……）。\n"
    "禁止：评价具体的人、评价任何群体、谈立场和价值观、写外貌。\n"
    "输出最多 3 行，每行一句，20~40 字，以「- 」开头。只输出这三行，不要开场白。\n"
    "如果素材里没有新东西，就原样输出上一次的经验（可以删掉过时的行）。"
)


def _clean_lines(text: str, limit: int) -> str:
    """只留合格的「- 」行：长度、黑名单、去重。"""
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("-*·").strip()
        if not line or len(line) < 6 or len(line) > 60:
            continue
        if any(w in line for w in _BANNED):
            continue
        if line in out:
            continue
        out.append(line)
        if len(out) >= limit:
            break
    return "\n".join("- " + line for line in out)


class Evolve:
    def __init__(self, profiles, cfg: dict[str, Any] | None = None, base_dir: str | Path = "data"):
        self.profiles = profiles
        self.cfg = dict(cfg or {})
        self.enabled = bool(self.cfg.get("enable", True)) and profiles is not None
        self.dir = Path(base_dir) / "self"
        self.every_days = float(self.cfg.get("every_days", 7) or 7)
        self.max_lines = int(self.cfg.get("max_lines", 3) or 3)
        self.min_new_samples = int(self.cfg.get("min_new_samples", 20) or 0)
        self.keep = int(self.cfg.get("keep", 8) or 8)
        self.min_samples = int(self.cfg.get("min_samples", 30) or 0)

    # ---- 读 ----

    def current(self) -> str:
        if not self.profiles:
            return ""
        try:
            return (self.profiles.get_kv("evolve:current") or "").strip()
        except Exception:
            return ""

    def prompt_note(self) -> str:
        """进 system prompt 的那一句。没有笔记就不占位置。"""
        note = self.current()
        if not self.enabled or not note:
            return ""
        return (
            "（你自己攒下来的经验，是提醒，不是人设：\n" + note +
            "\n照这个调整，别把它们念出来。）"
        )

    def versions(self) -> list[Path]:
        if not self.dir.is_dir():
            return []
        return sorted(self.dir.glob("*.md"), reverse=True)

    # ---- 判断该不该跑 ----

    def _due(self, now: float) -> bool:
        if not self.enabled:
            return False
        try:
            last = float(self.profiles.get_kv("evolve:last_ts") or 0)
            count = int(self.profiles.voice_count())
            last_count = int(self.profiles.get_kv("evolve:last_count") or 0)
        except Exception:
            return False
        if count < self.min_samples:
            return False
        if count - last_count < self.min_new_samples:
            return False
        return (now - last) >= self.every_days * 86400.0

    # ---- 写 ----

    def _materials(self) -> str:
        bits: list[str] = []
        try:
            pool = self.profiles.voice_pool(limit=40)
            top = sorted(pool, key=lambda r: (r.get("weight") or 0, r.get("uses") or 0), reverse=True)[:10]
            if top:
                bits.append("群里常说的话：\n" + "\n".join("- " + str(r.get("text") or "") for r in top))
        except Exception:
            pass
        try:
            events = self.profiles.emotion_events(time.time() - 7 * 86400, limit=10)
            kinds = [e.get("kind") for e in events if e.get("kind")]
            if kinds:
                bits.append("最近的情绪：\n" + "\n".join("- " + k for k in kinds))
        except Exception:
            pass
        prev = self.current()
        if prev:
            bits.append("上一次的经验：\n" + prev)
        return "\n\n".join(bits) or "（还没有素材）"

    async def run(self, ask: Callable[..., Any], now: float | None = None) -> str:
        """跑一次：生成 → 过滤 → 落盘 → 生效。返回新的笔记（失败返回空串）。"""
        if not self.enabled:
            return ""
        now = time.time() if now is None else float(now)
        try:
            resp = await ask([
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": self._materials()},
            ])
        except Exception as exc:
            print(f"[evolve] 生成失败: {exc}")
            return ""
        text = resp if isinstance(resp, str) else str((resp or {}).get("content") or "")
        note = _clean_lines(text, self.max_lines)
        if not note:
            print("[evolve] 生成的内容全被过滤掉了，保留上一版")
            return ""

        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M")
            (self.dir / f"{stamp}.md").write_text(note + "\n", encoding="utf-8")
            self.profiles.set_kv("evolve:current", note)
            self.profiles.set_kv("evolve:last_ts", str(now))
            self.profiles.set_kv("evolve:last_count", str(self.profiles.voice_count()))
            for old in self.versions()[self.keep:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception as exc:
            print(f"[evolve] 落盘失败: {exc}")
            return ""
        return note

    async def maybe_run(self, ask: Callable[..., Any], now: float | None = None) -> str:
        now = time.time() if now is None else float(now)
        if not self._due(now):
            return ""
        return await self.run(ask, now)

    def rollback(self, steps: int = 1) -> str:
        """回滚到上一版（steps=1 是上一版）。返回生效后的笔记，失败返回空串。"""
        files = self.versions()
        if len(files) <= steps:
            return ""
        target = files[steps]
        try:
            note = _clean_lines(target.read_text(encoding="utf-8"), self.max_lines)
            if not note:
                return ""
            self.profiles.set_kv("evolve:current", note)
            return note
        except Exception as exc:
            print(f"[evolve] 回滚失败: {exc}")
            return ""
