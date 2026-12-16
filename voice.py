#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""voice.py — 语气语料库：从聊天记录里攒「像人」的句子，按话题挑几条注入。

为什么需要它：人设文件只能给形容词和几条示例，真人说话的**长度分布、停顿、口癖**
是从大量真实句子里长出来的。这里把「群里的人怎么说话」和「自己哪句被人接住了」
攒进 profiles.db，每轮挑 2~4 条塞进 system，让模型照着当下的语感说。

学习是持续、可衰减的：
- **收割**：按 rowid 增量扫 history 的 turns（默认每 10 分钟一批），过滤掉链接、
  指令、占位符、长文、纯数字，留下 2~40 字的真人句子。
- **反馈**：下一句被人接住（不是「说人话」「听不懂」这类）→ 自己那句话权重 +0.15；
  被嫌/被纠正 → -0.6。权重封顶 5，沉底的会被 prune 掉。
- **衰减**：久没被用到的按 decay_days 半衰期降权，老梗不会一直霸榜。
- **检索**：按当前这句话的关键词命中 + 权重 + 衰减打分，取前 N 条，重复的合并。

代价：每轮注入约 60~120 字，零额外模型调用。
"""

from __future__ import annotations

import re
import time
from typing import Any

from history import keywords

_SPEAKER_RE = re.compile(r"^[^：]{0,40}\(\d+\)：")
_LINK_RE = re.compile(r"https?://|www\.", re.I)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PUNCT_ONLY_RE = re.compile(r"^[\s\W_]+$", re.U)

# 负面反馈：这句话说明上一条回复没被接住（被嫌、被纠正、被嫌烦）
_NEGATIVE = (
    "说人话", "听不懂", "答非所问", "你在说什么", "别复读", "复读机",
    "闭嘴", "滚", "烦不烦", "没用", "重说",
)

# 场景标签：只用来给语料分桶，检索仍以关键词为准
_TAGS = (
    ("吃", ("吃", "饭", "饿", "请客", "白饭", "外卖", "奶茶")),
    ("作息", ("睡", "困", "熬夜", "几点", "起床")),
    ("被夸", ("谢谢", "喜欢", "可爱", "厉害", "好听", "牛")),
    ("冲突", ("滚", "烦", "闭嘴", "讨厌", "傻逼")),
    ("笑", ("哈哈", "笑死", "草", "乐")),
    ("提问", ("?", "？", "吗", "怎么", "为什么", "啥")),
)


class VoiceBook:
    """语料库的读写都在这里；存储交给 Profiles（schema 只由 profiles.py 管）。"""

    def __init__(self, profiles, cfg: dict[str, Any] | None = None):
        self.profiles = profiles
        cfg = dict(cfg or {})
        self.enabled = bool(cfg.get("enable", True)) and profiles is not None
        self.pick_n = max(1, int(cfg.get("pick", 3) or 3))
        self.max_chars = max(6, int(cfg.get("max_chars", 40) or 40))
        self.self_max_chars = max(6, int(cfg.get("self_max_chars", 60) or 60))
        self.human_weight = float(cfg.get("human_weight", 1.0) or 1.0)
        self.self_weight = float(cfg.get("self_weight", 0.7) or 0.7)
        self.decay_days = max(1.0, float(cfg.get("decay_days", 60) or 60))
        self.pool = max(20, int(cfg.get("pool", 400) or 400))
        self.max_keep = max(50, int(cfg.get("max_keep", 800) or 800))
        self.harvest_batch = max(20, int(cfg.get("harvest_batch", 200) or 200))
        self.harvest_minutes = max(0.0, float(cfg.get("harvest_minutes", 10) or 0))
        self._last_harvest = 0.0

    # ---- 收割 ----

    def _candidate(self, role: str, content: str) -> str:
        """一条 turns 记录值不值得当语料；不值得返回空串。"""
        text = str(content or "").strip()
        if not text:
            return ""
        if role == "user":
            text = _SPEAKER_RE.sub("", text).strip()
            lo, hi = 1, self.max_chars
        else:
            lo, hi = 1, self.self_max_chars
        if not (lo <= len(text) <= hi):
            return ""
        if _LINK_RE.search(text) or "@" in text or "[" in text or "]" in text:
            return ""
        if text.startswith(("/", "!", "！", "（", "…", "。", "，")):
            return ""
        if "下略" in text or "本次回复失败" in text:
            return ""
        if not _CJK_RE.search(text) or _PUNCT_ONLY_RE.match(text):
            return ""
        digits = sum(ch.isdigit() for ch in text)
        if digits > len(text) * 0.4:
            return ""
        return text

    def _tags(self, text: str) -> str:
        return ",".join(name for name, words in _TAGS if any(w in text for w in words))

    def harvest(self, history, now: float | None = None, force: bool = False) -> int:
        """增量收割一批对话，返回新增/加权的条数。内部自带节流，可以每轮都调。"""
        if not self.enabled:
            return 0
        now = time.time() if now is None else float(now)
        if not force and now - self._last_harvest < self.harvest_minutes * 60:
            return 0
        self._last_harvest = now
        try:
            mark = int(float(self.profiles.get_kv("voice:rowid") or 0))
        except (TypeError, ValueError):
            mark = 0
        # 只收群聊：私聊里的话不该被当成群里的语料（同样的句子换个群说出去就是泄露）
        rows = history.turns_since(mark, self.harvest_batch, prefix="g%")
        if not rows:
            return 0
        added = 0
        for _rid, role, content in rows:
            text = self._candidate(role, content)
            if not text:
                continue
            weight = self.human_weight if role == "user" else self.self_weight
            self.profiles.add_voice(
                text, source=("human" if role == "user" else "self"),
                tags=self._tags(text), weight=weight, now=now,
            )
            added += 1
        try:
            self.profiles.set_kv("voice:rowid", str(rows[-1][0]))
        except Exception:
            pass
        if added:
            self.profiles.prune_voice(self.max_keep)
        return added

    # ---- 反馈 ----

    def observe(self, prev_reply: str, new_text: str, now: float | None = None) -> None:
        """新消息到了：看看上一句自己说的话有没有被接住，给自己那句话加减权。"""
        if not self.enabled:
            return
        prev = str(prev_reply or "").strip()
        new = str(new_text or "").strip()
        if not prev or not new:
            return
        if any(w in new for w in _NEGATIVE):
            self.profiles.bump_voice(prev, -0.6)
            return
        if new.startswith(("/", "!", "！")):
            return  # 指令不算接话
        cand = self._candidate("assistant", prev)
        if cand:
            self.profiles.add_voice(cand, source="self", tags=self._tags(cand),
                                    weight=self.self_weight * 0.5, now=now)
        self.profiles.bump_voice(prev, 0.15)

    # ---- 检索 ----

    def pick(self, query: str, k: int | None = None, now: float | None = None) -> list[str]:
        """按当前这句话挑几条语料。返回纯文本，调用方直接拼进 system。"""
        if not self.enabled:
            return []
        k = max(1, int(k or self.pick_n))
        pool = self.profiles.voice_pool(self.pool)
        if not pool:
            return []
        now = time.time() if now is None else float(now)
        words = keywords(query or "")
        scored: list[tuple[float, dict]] = []
        for row in pool:
            base = float(row.get("weight") or 0)
            last = float(row.get("last_used") or 0) or float(row.get("ts") or 0) or now
            age_days = max(0.0, now - last) / 86400.0
            decay = 0.5 ** (age_days / self.decay_days)
            hits = sum(1 for w in words if w in str(row.get("text") or ""))
            score = base * decay + hits * 1.5
            if words and not hits:
                score -= 1.0  # 跟话题无关的只当兜底，别把相关的挤掉
            scored.append((score, row))
        scored.sort(key=lambda x: -x[0])

        out: list[str] = []
        ids: list[int] = []
        seen: set[str] = set()
        for score, row in scored:
            if score <= 0:
                continue
            text = str(row.get("text") or "").strip()
            if not text:
                continue
            key = re.sub(r"[\s，。！？!?、,.…~～（）()]+", "", text)[:8]
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(text)
            ids.append(int(row.get("id") or 0))
            if len(out) >= k:
                break
        if ids:
            self.profiles.mark_voice_used(ids, now)
        return out

    # ---- 查询 ----

    def stats(self) -> dict:
        if not self.enabled:
            return {"enable": False, "count": 0}
        pool = self.profiles.voice_pool(1)
        return {"enable": True, "count": self.profiles.voice_count(),
                "top": pool[0]["text"] if pool else ""}
