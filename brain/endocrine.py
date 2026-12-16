#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""endocrine.py — 内分泌系统：六种「激素」，情绪是它们的读出，而不是一个独立变量。

为什么不直接用 valence/arousal 两个数：两维只能描述「此刻什么感觉」，描述不了
「为什么会这样感觉、多久才会好」。被骂一句和连续被骂一下午，此刻的 valence 可能一样，
但后者应该**更久才缓过来、更容易再被点着** —— 这需要不同时间尺度的变量叠在一起：

    多巴胺 DA     30min   奖励/期待：被夸、办成事、新鲜话题     → 话多、主动
    血清素 5HT    12h     稳定/满足：长期友好、平稳             → 低了易烦躁
    皮质醇 CORT   3h      压力：被骂、被催、失败                → 回复短、防御；增强负面记忆
    催产素 OXT    6h      亲密：温暖互动（**按人分量** + 全局）  → 对这个人更亲近
    去甲肾 NE     15min   警觉：@、意外、冲突                   → 唤醒度
    乙酰胆碱 ACh  20min   注意/学习：新信息、被提问             → 记忆编码更牢

规则和项目里其它模块一致：**读时惰性结算**，不跑后台循环；没运行的那几个小时也该「过去」。
每种激素向自己的基线（setpoint）指数回落；基线 = 性格（temperament），可配置、会慢慢漂移。
"""

from __future__ import annotations

import math
import time
from typing import Any

# name: (默认基线, 半衰期分钟)
HORMONES: dict[str, tuple[float, float]] = {
    "dopamine": (0.40, 30.0),
    "serotonin": (0.55, 720.0),
    "cortisol": (0.25, 180.0),
    "oxytocin": (0.30, 360.0),
    "norepinephrine": (0.30, 15.0),
    "acetylcholine": (0.40, 20.0),
}

CN = {
    "dopamine": "多巴胺",
    "serotonin": "血清素",
    "cortisol": "皮质醇",
    "oxytocin": "催产素",
    "norepinephrine": "去甲肾上腺素",
    "acetylcholine": "乙酰胆碱",
}

# 事件 → 各激素的推动量（软饱和：正推按 (1-x) 缩放，负推按 x 缩放，永远不会越界）。
# 「oxytocin_p」是对**这个人**的催产素分量，「oxytocin」是全局的。
EVENTS: dict[str, dict[str, float]] = {
    "praised": {"dopamine": 0.18, "oxytocin_p": 0.15, "oxytocin": 0.02, "serotonin": 0.02, "cortisol": -0.06},
    "snapped": {"cortisol": 0.30, "norepinephrine": 0.25, "dopamine": -0.10, "serotonin": -0.05, "oxytocin_p": -0.12},
    "rushed": {"cortisol": 0.10, "norepinephrine": 0.10},
    "ignored": {"dopamine": -0.10, "cortisol": 0.05, "oxytocin": -0.03},
    "fun": {"dopamine": 0.14, "norepinephrine": 0.08, "acetylcholine": 0.08},
    "done": {"dopamine": 0.14, "serotonin": 0.02, "cortisol": -0.05},
    "failed": {"cortisol": 0.15, "dopamine": -0.10, "norepinephrine": 0.10},
    "teased": {"dopamine": 0.08, "norepinephrine": 0.10, "oxytocin_p": 0.05},
    # 下面几种是大脑自己产生的（不是好感/情绪判官给的）
    "chat": {"oxytocin_p": 0.025, "oxytocin": 0.004, "norepinephrine": 0.015},   # 有人搭理你（全局克制，个人分量为主）
    "mentioned": {"norepinephrine": 0.10},                                    # 被 @/被点名
    "question": {"acetylcholine": 0.08},                                      # 被问问题
    "novel": {"acetylcholine": 0.12, "dopamine": 0.04},                       # 学到新东西
    "warm": {"oxytocin_p": 0.12, "oxytocin": 0.025, "serotonin": 0.015, "cortisol": -0.04},  # 倾诉/贴贴
    "rest": {"cortisol": -0.15, "serotonin": 0.04},                           # 睡了一觉
}


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _push(level: float, delta: float) -> float:
    """软饱和：越接近边界越难再推。"""
    if delta >= 0:
        return _clamp(level + delta * (1.0 - level))
    return _clamp(level + delta * level)


class Endocrine:
    """激素状态。持久化走 `store`（BrainStore），只用它的 kv 接口。"""

    def __init__(self, store, cfg: dict[str, Any] | None = None):
        self.store = store
        cfg = dict(cfg or {})
        temper = dict(cfg.get("temperament") or {})
        self.half: dict[str, float] = {}
        self.default_set: dict[str, float] = {}
        for name, (base, half) in HORMONES.items():
            self.default_set[name] = _clamp(float(temper.get(name, base)))
            self.half[name] = float((cfg.get("half_life_min") or {}).get(name, half))
        self.arousal_base = float(cfg.get("arousal_base", 0.35))
        # 基线漂移的上下限：防止「养歪」—— 长期被骂也不至于变成永久抑郁
        self.drift_limit = float(cfg.get("drift_limit", 0.15))

    # ---- 基线（性格） ----

    def setpoint(self, name: str) -> float:
        got = self.store.kv_get(f"set:{name}")
        return float(got[0]) if got else self.default_set[name]

    def drift_setpoint(self, name: str, toward: float, rate: float = 0.01) -> float:
        """把基线往 `toward` 挪一小步（睡眠时调用）。夹在默认值 ± drift_limit 内。"""
        cur = self.setpoint(name)
        new = cur + (float(toward) - cur) * rate
        base = self.default_set[name]
        new = _clamp(new, base - self.drift_limit, base + self.drift_limit)
        self.store.kv_set(f"set:{name}", new)
        return new

    # ---- 读 ----

    def _decayed(self, key: str, name: str, now: float) -> float:
        base = self.setpoint(name)
        got = self.store.kv_get(key)
        if not got:
            return base
        value, ts = got
        half = max(1.0, self.half[name])
        k = 0.5 ** (max(0.0, now - float(ts)) / (half * 60.0))
        return base + (float(value) - base) * k

    def level(self, name: str, now: float | None = None) -> float:
        now = time.time() if now is None else float(now)
        return _clamp(self._decayed(f"h:{name}", name, now))

    def bond(self, qq: str, now: float | None = None) -> float:
        """对某个人的催产素分量 0~1。"""
        if not qq:
            return self.setpoint("oxytocin")
        now = time.time() if now is None else float(now)
        return _clamp(self._decayed(f"oxt:{qq}", "oxytocin", now))

    def levels(self, now: float | None = None) -> dict[str, float]:
        now = time.time() if now is None else float(now)
        return {n: round(self.level(n, now), 3) for n in HORMONES}

    def readout(self, now: float | None = None) -> tuple[float, float]:
        """激素 → (valence -1..1, arousal 0..1)。全部在基线上时恰好是 (0, arousal_base)。"""
        now = time.time() if now is None else float(now)
        d = {n: self.level(n, now) - self.setpoint(n) for n in HORMONES}
        dv = (0.9 * d["dopamine"] + 0.6 * d["serotonin"] + 0.4 * d["oxytocin"]
              - 1.0 * d["cortisol"])
        v = math.tanh(2.2 * dv)
        a = _clamp(self.arousal_base + 0.8 * d["norepinephrine"] + 0.4 * d["dopamine"]
                   + 0.5 * d["cortisol"])
        return v, a

    def encode_gain(self, now: float | None = None) -> float:
        """此刻记东西牢不牢：警觉 + 专注 + 情绪强度。1.0 是平常，最高约 2。"""
        now = time.time() if now is None else float(now)
        ne = self.level("norepinephrine", now) - self.setpoint("norepinephrine")
        ach = self.level("acetylcholine", now) - self.setpoint("acetylcholine")
        cort = self.level("cortisol", now) - self.setpoint("cortisol")
        return _clamp(1.0 + 1.2 * max(0.0, ne) + 1.2 * max(0.0, ach) + 0.8 * max(0.0, cort), 0.6, 2.0)

    def recall_gain(self, now: float | None = None) -> float:
        """此刻想东西顺不顺：皮质醇高轻度影响联想，但保底 0.75 以免丢失事实能力。"""
        now = time.time() if now is None else float(now)
        cort = self.level("cortisol", now) - self.setpoint("cortisol")
        ach = self.level("acetylcholine", now) - self.setpoint("acetylcholine")
        return _clamp(1.0 - 0.8 * max(0.0, cort) + 0.5 * max(0.0, ach), 0.75, 1.3)

    # ---- 写 ----

    def stimulate(self, kind: str, qq: str = "", scale: float = 1.0,
                  now: float | None = None, extra: dict[str, float] | None = None) -> None:
        """一件事发生了：按事件表推动激素。`scale` 由好感/敏感度给（熟人呛一句不那么疼）。"""
        now = time.time() if now is None else float(now)
        table = dict(EVENTS.get(kind, {}))
        for k, v in (extra or {}).items():
            table[k] = table.get(k, 0.0) + float(v)
        if not table:
            return
        scale = float(scale)
        # 高频闲聊脱敏：90 秒内连续说话不再线性累加全局兴奋度，避免群聊把激素顶死
        if kind == "chat":
            last = self.store.kv_get(f"chat_ts:{qq or '_'}")
            if last and 0.0 <= (now - last[1]) < 90.0:
                scale *= max(0.25, (now - last[1]) / 90.0)
            self.store.kv_set(f"chat_ts:{qq or '_'}", 1.0, now)
        for key, delta in table.items():
            delta *= scale
            if key == "oxytocin_p":
                if not qq:
                    continue
                cur = self.bond(qq, now)
                self.store.kv_set(f"oxt:{qq}", _push(cur, delta), now)
                continue
            if key not in HORMONES:
                continue
            cur = self.level(key, now)
            self.store.kv_set(f"h:{key}", _push(cur, delta), now)

    def settle_sleep(self, now: float | None = None) -> None:
        """睡眠复位：把过高的短效唤醒/奖赏激素温和拉回基线一半，恢复次日情绪动态范围。"""
        now = time.time() if now is None else float(now)
        for name in ("dopamine", "norepinephrine", "acetylcholine", "oxytocin"):
            cur = self.level(name, now)
            sp = self.setpoint(name)
            self.store.kv_set(f"h:{name}", cur + (sp - cur) * 0.5, now)

    def top_bonds(self, limit: int = 5, now: float | None = None) -> list[tuple[str, float]]:
        now = time.time() if now is None else float(now)
        out: list[tuple[str, float]] = []
        for k, _v, _ts in self.store.kv_prefix("oxt:"):
            qq = k[4:]
            if qq:
                out.append((qq, round(self.bond(qq, now), 3)))
        out.sort(key=lambda x: -x[1])
        return out[:limit]

    # ---- 描述 ----

    def describe(self, now: float | None = None, qq: str = "") -> list[str]:
        """偏离基线明显的激素 → 一句身体感受（不报名字和数字，给 prompt 用）。"""
        now = time.time() if now is None else float(now)
        out: list[str] = []
        d = {n: self.level(n, now) - self.setpoint(n) for n in HORMONES}
        bond_d = (self.bond(qq, now) - self.setpoint("oxytocin")) if qq else 0.0
        if d["cortisol"] > 0.12:
            if bond_d > 0.20:
                out.append("心里有点紧，但对着熟人不必带刺")
            else:
                out.append("心里绷着一根弦，有点紧")
        if d["dopamine"] > 0.12:
            out.append("有点兴头，想多聊")
        elif d["dopamine"] < -0.10:
            out.append("提不起什么兴致")
        if d["serotonin"] < -0.08:
            out.append("耐心比平时少")
        if d["norepinephrine"] > 0.15:
            out.append("精神一下子提起来了")
        if d["acetylcholine"] > 0.12:
            out.append("注意力很集中")
        if bond_d > 0.25:
            out.append("跟这个人很亲近，待着自在")
        elif bond_d > 0.12:
            out.append("跟这个人处得挺熟，说话不用太拘谨")
        return out
