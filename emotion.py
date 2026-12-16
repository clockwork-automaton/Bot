#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""emotion.py — 短期情绪：不是「心情好不好」，是「刚才那一下」。

life.py 的 mood 是几小时的底色（半衰期 6h），太慢，解释不了「被呛了一句，下一条
回复明显变短」。这里补一层分钟级的东西：

  1. **两维**：valence（-1 烦 … +1 爽）+ arousal（0 没劲 … 1 来劲）。一个数只能
     分「好/不好」，两维才分得出「烦」「低落」「炸毛」「来劲」—— 语气才不像复读。
  2. **有起因**：每次变化写一条事件（谁、因为什么），24h 内可回看。所以它能在几轮
     之后还提一句「你刚才那句我还记着呢」，而不是无缘无故变脸。
  3. **会退**：读的时候按半衰期惰性结算（默认 45 分钟），不跑后台循环。
  4. **会外溢**：被 A 惹毛之后，对 B 的初始语气带一点刺 —— 但**封顶**且几分钟就退。
  5. **有出口**：不只是形容词。语气、句长、要不要接这句闲聊、晚多久回，都由它决定。

和 affinity 的分工：affinity 是「对这个人」的长期观感（0~100，几天才动），
emotion 是「此刻」的状态（谁都能推一下，一小时后自己回平）。
"""

from __future__ import annotations

import random
import time
from typing import Any

# 事件 → (Δvalence, Δarousal)。数值不大：单条消息不该把情绪掀翻，
# 攒几条才看得出变化。
_KINDS: dict[str, tuple[float, float]] = {
    "praised": (0.30, 0.12),   # 被夸/被谢
    "snapped": (-0.45, 0.35),  # 被呛/被骂
    "rushed": (-0.12, 0.10),   # 被催
    "ignored": (-0.15, -0.08), # 说了没人接
    "fun": (0.20, 0.25),       # 聊到喜欢的东西
    "done": (0.18, 0.10),      # 办成一件事
    "failed": (-0.20, 0.12),   # 工具/任务失败
    "teased": (0.10, 0.15),    # 被开玩笑（不是恶意）
}

# 每种情绪配一句「怎么说话」，别让模型自己发挥成鸡汤
_HINTS = {
    "炸毛": "短、硬、不想多解释；但只冲惹你的那个人，别扩大",
    "有点烦": "话少一点，能一句说完就别两句；不主动找话题",
    "闷": "提不起劲，别主动起头，别人问就答",
    "平静": "正常说话",
    "还行": "正常说话，可以稍微放松一点",
    "来劲": "愿意多说两句，接得住梗",
    "兴奋": "话多一点、快一点，但别刷屏",
}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class Emotion:
    def __init__(self, profiles, cfg: dict[str, Any] | None = None,
                 mood: Any = None, mood_sink: Any = None, brain: Any = None):
        """`mood` / `mood_sink` 来自 life.py：心情是**底座**，情绪在它上面浮动。

        - `mood()` → 当前心情 -1..1，作为情绪的基线（心情差，基线就低）；
        - `mood_sink(delta)` → 把情绪沉淀回心情（慢积分），单条很小，几十条才看得出。
        """
        self.profiles = profiles
        # 仿生大脑（brain/）：开着时情绪不再自己记 valence/arousal，而是**激素的读出** ——
        # 事件推激素，激素按各自半衰期回落，这里只负责把它说成人话、给行为出口。
        self.brain = brain if (brain is not None and getattr(brain, "enabled", False)) else None
        self.mood = mood
        self.mood_sink = mood_sink
        self.cfg = dict(cfg or {})
        self.mood_weight = float(self.cfg.get("mood_weight", 0.55) or 0)
        self.mood_sink_ratio = float(self.cfg.get("mood_sink_ratio", 0.12) or 0)
        self.enabled = bool(self.cfg.get("enable", True)) and profiles is not None
        self.half_life_min = float(self.cfg.get("half_life_min", 45) or 45)
        self.arousal_base = float(self.cfg.get("arousal_base", 0.35) or 0.35)
        self.spill_window_min = float(self.cfg.get("spill_window_min", 20) or 20)
        self.spill_max = float(self.cfg.get("spill_max", 0.18) or 0)
        self.skip_below = float(self.cfg.get("skip_below", -0.4))
        self.skip_prob = float(self.cfg.get("skip_prob", 0.3) or 0)
        self.delay_max = float(self.cfg.get("delay_max_sec", 3.0) or 0)
        self.event_ttl_hours = float(self.cfg.get("event_ttl_hours", 24) or 24)

    # ---- 基础 ----

    @staticmethod
    def _now(now: float | None) -> float:
        return time.time() if now is None else float(now)

    def _decay(self, key: str, base: float, now: float) -> float:
        if not self.profiles:
            return base
        got = self.profiles.get_emotion(key)
        if not got:
            return base
        value, ts = got
        half = max(1.0, self.half_life_min)
        return base + (float(value) - base) * (0.5 ** (max(0.0, now - ts) / (half * 60.0)))

    def _baseline(self) -> float:
        """心情给的基线。心情差 → 基线为负，同样一件事更容易变"烦"。"""
        if not self.mood:
            return 0.0
        try:
            return _clamp(float(self.mood()), -1.0, 1.0)
        except Exception:
            return 0.0

    def state(self, now: float | None = None) -> dict:
        """返回的 valence 是**有效情绪** = 心情基线 + 事件浮动。

        `raw` 是纯事件那部分 —— 判断"要不要专门说一句情绪"时看它，
        免得心情不好时每句都重复一遍「你现在有点闷」。
        """
        now = self._now(now)
        if self.brain is not None:
            raw, a = self.brain.readout(now)
        else:
            raw = self._decay("valence", 0.0, now)
            a = _clamp(self._decay("arousal", self.arousal_base, now), 0.0, 1.0)
        mood = self._baseline()
        v = _clamp(mood * self.mood_weight + raw, -1.0, 1.0)
        return {"valence": round(v, 2), "arousal": round(a, 2),
                "raw": round(raw, 2), "mood": round(mood, 2), "label": self.label(v, a)}

    @staticmethod
    def label(valence: float, arousal: float) -> str:
        """两维 → 一个能说出口的词。顺序有讲究：先判极端，再判平淡。"""
        if valence <= -0.45 and arousal >= 0.55:
            return "炸毛"
        if valence <= -0.30:
            return "有点烦"
        if valence <= -0.15:
            return "闷"
        if valence >= 0.45 and arousal >= 0.6:
            return "兴奋"
        if valence >= 0.30:
            return "来劲"
        if valence >= 0.12:
            return "还行"
        return "平静"

    # ---- 写入 ----

    def add(self, kind: str, qq: str = "", reason: str = "", now: float | None = None,
            dv: float | None = None, da: float | None = None, scale: float = 1.0) -> dict:
        """记一件事，并推动当前情绪。返回推完之后的 state。

        `scale` 是好感度给的系数（见 `Affinity.bond`）：**同一句话，熟人说和生人说，
        感受不一样**。好感度是底座，情绪在它上面浮动，不是两套独立的判断。
        """
        if not self.enabled:
            return self.state(now)
        now = self._now(now)
        d_dv, d_da = _KINDS.get(kind, (0.0, 0.0))
        if dv is not None:
            d_dv = float(dv)
        if da is not None:
            d_da = float(da)
        if not d_dv and not d_da:
            return self.state(now)
        d_dv *= float(scale)
        d_da *= float(scale)
        try:
            self.profiles.add_emotion_event(qq, kind, d_dv, d_da, reason, now)
            if self.brain is not None:
                # 事件交给内分泌：同一件事推的是几种激素，各自按自己的节奏退
                self.brain.feel(kind, qq, scale=float(scale), now=now)
            v = _clamp(self._decay("valence", 0.0, now) + d_dv, -1.0, 1.0)
            a = _clamp(self._decay("arousal", self.arousal_base, now) + d_da, 0.0, 1.0)
            self.profiles.set_emotion("valence", v, now)
            self.profiles.set_emotion("arousal", a, now)
            # 情绪沉淀成心情（慢积分）：单条只有 12%，几十条才挪得动底色
            if self.mood_sink and d_dv:
                try:
                    self.mood_sink(d_dv * self.mood_sink_ratio)
                except Exception:
                    pass
            # 事件只留一天：够「几轮之后还记着」，不会无限长
            self.profiles.prune_emotion_events(now - self.event_ttl_hours * 3600.0)
        except Exception as exc:  # 情绪是锦上添花，坏了不能影响聊天
            print(f"[emotion] add 失败: {exc}")
        return self.state(now)

    def on_affinity(self, delta: float, qq: str, text: str = "", now: float | None = None,
                    scale: float = 1.0) -> None:
        """好感结算顺手喂情绪：被夸 → 来劲，被呛 → 炸毛。

        只在好感**真的有变化**时调用（中性不喂），所以不会凭空产生情绪。
        `scale` 来自好感度本身：亲近的人呛一句，没那么疼；不熟的人呛一句，一点就着。
        """
        if not self.enabled or not delta:
            return
        # 系数按方向取：亲近的人呛你更不疼（×0.5），夸你更受用（×2）。
        # 只放大/缩小"感受"，不改好感分本身 —— 好感是底座，这里是它上面的浮动。
        factor = scale if delta < 0 else (1.0 / scale if scale > 0 else 1.0)
        factor = max(0.4, min(2.5, factor))
        kind = "praised" if delta > 0 else "snapped"
        self.add(kind, qq, (text or "")[:60], now, scale=factor)

    # ---- 读出 ----

    def _recent(self, now: float, minutes: float) -> list[dict]:
        if not self.profiles:
            return []
        try:
            return self.profiles.emotion_events(now - minutes * 60.0, limit=8)
        except Exception:
            return []

    def _why(self, qq: str, now: float) -> tuple[str, bool]:
        """给一句「为什么」，以及有没有对别人的火气在（外溢）。"""
        events = self._recent(now, self.spill_window_min)
        mine = [e for e in events if e.get("qq") == qq and e.get("dv", 0) < 0]
        others = [e for e in events if e.get("qq") != qq and e.get("dv", 0) < 0]
        why = ""
        if mine:
            why = "刚才他那句话让你有点堵"
        elif events and events[0].get("dv", 0) > 0:
            why = "刚才聊得还行"
        spill = bool(others) and self.spill_max > 0
        return why, spill

    def prompt(self, qq: str = "", name: str = "", now: float | None = None) -> str:
        """给 system prompt 的一句「此刻的情绪」。空串表示不注入。

        只说体感和起因，**不报数字、不说档位**：报了「valence -0.4」，模型就会去演这个数。
        """
        if not self.enabled:
            return ""
        now = self._now(now)
        st = self.state(now)
        label = st["label"]
        if label == "平静":
            return ""
        # 只有"事件"引起的情绪才值得专门说一句；纯粹是心情底色的话，
        # life.prompt 已经在说了 —— 两处都提就成了祥林嫂。
        if abs(st.get("raw", 0.0)) < 0.1:
            return ""
        why, spill = self._why(qq, now)
        bits = [f"你现在的情绪：{label}"]
        if why:
            bits.append(why)
        if spill and name:
            bits.append(f"刚才在别人那儿受了点气，别撒到 {name} 身上")
        hint = _HINTS.get(label)
        if hint:
            bits.append(f"语气：{hint}")
        return (
            "（" + "；".join(bits) + "。情绪别直接说出来，也别拿它当借口拒人；"
            "该做的事照样做。）"
        )

    # ---- 行为出口 ----

    def reply_budget(self, now: float | None = None) -> dict:
        """这一刻的「回复预算」：要不要拖一会儿、要不要干脆不接。

        - 负情绪 → 拖 0~delay_max 秒（人烦的时候回得慢）。
        - 只在**闲聊插话**（lite）里允许「不接」：正经被叫到必须回，
          不能因为闹脾气把人晾着。
        """
        if not self.enabled:
            return {"delay": 0.0, "skip_prob": 0.0}
        st = self.state(now)
        v = st["valence"]
        delay = 0.0
        if v < -0.15:
            delay = round(min(self.delay_max, self.delay_max * (-v)), 1)
        skip = 0.0
        if v < self.skip_below:
            skip = min(0.8, self.skip_prob * (-v) / max(0.01, abs(self.skip_below)))
        return {"delay": delay, "skip_prob": skip}

    def should_skip_lite(self, now: float | None = None) -> bool:
        """闲聊插话要不要放过这一句（只在 lite 路径里问）。"""
        p = self.reply_budget(now)["skip_prob"]
        return bool(p > 0 and random.random() < p)

    def stats(self, now: float | None = None) -> dict:
        now = self._now(now)
        st = self.state(now)
        st["recent"] = [
            {"kind": e.get("kind"), "reason": e.get("reason"), "ago_min": round((now - float(e.get("ts") or now)) / 60.0)}
            for e in self._recent(now, 120)[:5]
        ]
        return st
