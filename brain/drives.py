#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""drives.py — 下丘脑：孤独、无聊、好奇。让它不只是「被动接话」。

三个驱力都是读时算的 0~1：

- **孤独**：距离上次有人（温暖地）搭理它越久越高；催产素低时涨得更快。深夜涨得慢
  （人睡觉时也不太觉得孤独）。有人聊天就回落。
- **无聊**：距离上次遇到新鲜事（学到新东西 / 有意思的话题）越久越高。
- **好奇**：记忆里「没下文」的事（小明说明天面试 → 结果呢？）攒得越多越高。

驱力**只决定「想不想说、想说什么」**，不决定「能说几次」—— 主动开口照样走
bot_core 里的限频（quiet_hours / max_per_hour / 静默），这里不碰。
"""

from __future__ import annotations

import datetime
import math
import time
from typing import Any


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


class Drives:
    def __init__(self, store, endocrine, memory, cfg: dict[str, Any] | None = None):
        self.store = store
        self.endo = endocrine
        self.memory = memory
        cfg = dict(cfg or {})
        self.lonely_tau = float(cfg.get("lonely_tau_hours", 6) or 6)
        self.bored_tau = float(cfg.get("bored_tau_hours", 3) or 3)
        self.loop_cooldown_hours = float(cfg.get("loop_cooldown_hours", 24) or 24)
        self.night = tuple(cfg.get("night_hours") or (1, 8))

    # ---- 落账 ----

    def social(self, now: float | None = None) -> None:
        self.store.kv_set("drive:social", 1.0, now)

    def novel(self, now: float | None = None) -> None:
        self.store.kv_set("drive:novel", 1.0, now)

    # ---- 读 ----

    def _awake_hours_since(self, ts: float, now: float) -> float:
        """距 ts 过了多少「醒着的」小时：夜里那几个小时按 1/4 算。"""
        span = max(0.0, now - ts)
        if span <= 0:
            return 0.0
        # 粗算：按小时步进，最多看 72 小时（再久早就饱和了）
        hours = 0.0
        step = 3600.0
        t = max(ts, now - 72 * 3600.0)
        lo, hi = int(self.night[0]), int(self.night[1])
        while t < now:
            h = datetime.datetime.fromtimestamp(t).hour
            seg = min(step, now - t) / 3600.0
            hours += seg * (0.25 if lo <= h < hi else 1.0)
            t += step
        return hours

    def loneliness(self, now: float | None = None) -> float:
        now = time.time() if now is None else float(now)
        got = self.store.kv_get("drive:social")
        if not got:
            return 0.0
        h = self._awake_hours_since(got[1], now)
        oxt = self.endo.level("oxytocin", now)
        tau = self.lonely_tau * (0.6 + 0.8 * oxt)    # 催产素高 → 更耐得住
        return _clamp(1.0 - math.exp(-h / max(0.5, tau)))

    def boredom(self, now: float | None = None) -> float:
        now = time.time() if now is None else float(now)
        got = self.store.kv_get("drive:novel")
        if not got:
            return 0.0
        h = self._awake_hours_since(got[1], now)
        return _clamp(1.0 - math.exp(-h / max(0.5, self.bored_tau)))

    def curiosity(self, now: float | None = None) -> float:
        loops = self.memory.open_loops(now, max_age_days=14.0, limit=5)
        return _clamp(0.2 * len(loops))

    def state(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        return {
            "loneliness": round(self.loneliness(now), 2),
            "boredom": round(self.boredom(now), 2),
            "curiosity": round(self.curiosity(now), 2),
        }

    def note(self, now: float | None = None, who_name: str = "") -> str:
        """给「主动开口」那条 prompt 的一句内心状态。没什么想法就空串。"""
        now = time.time() if now is None else float(now)
        st = self.state(now)
        bits: list[str] = []
        if st["loneliness"] >= 0.6:
            bits.append(f"好一阵没人理你了，有点想{who_name or '找人'}说说话")
        elif st["loneliness"] >= 0.35:
            bits.append("有点闲，想找人说两句")
        if st["boredom"] >= 0.6:
            bits.append("最近没什么新鲜事，有点无聊")
        loops = self.memory.open_loops(now, limit=6)
        cooldown_sec = max(0.0, self.loop_cooldown_hours) * 3600.0
        fresh_loops = []
        for n in loops:
            nid = n.get("id")
            if nid is not None and cooldown_sec > 0:
                asked = self.store.kv_get(f"drive:loop_asked:{nid}")
                if asked and (now - float(asked[1])) < cooldown_sec:
                    continue
            fresh_loops.append(n)
            if len(fresh_loops) >= 2:
                break
        if fresh_loops:
            bits.append("你心里还惦记着：" + "；".join(str(n["content"]) for n in fresh_loops)
                        + "（可以问问后来怎么样了，但如果最近已经问过或对方已答复，就不要重复追问）")
            if cooldown_sec > 0:
                for n in fresh_loops:
                    if n.get("id") is not None:
                        self.store.kv_set(f"drive:loop_asked:{n['id']}", 1.0, now)
        if not bits:
            return ""
        return "（你此刻的内心：" + "；".join(bits) + "。想不想开口还是你自己定。）"
