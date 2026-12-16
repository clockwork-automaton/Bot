#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""style.py — 回复风格的有效性：这个群里，**哪种回法**被接得住。

voice.py 学的是「句子本身像不像人」，这里学的是「这样回有没有人接」——
两回事。一句很自然的话，如果太长、太客气、太爱解释，群里照样没人理。

做法是纯统计，**不花一次模型调用**：

  1. 给每条自己发出去的回复打几个特征桶（长度 / 有没有表情 / 有没有抛问题 /
     够不够直接 / 是不是拆成了几条）；
  2. 看**下一条人类消息**的反应：接住（哈哈/确实/懂了/追问）记 hit，
     被嫌（说人话/太长/答非所问）记 miss，看不出就不记；
  3. 按特征累计，用拉普拉斯平滑算「接住率」，样本够多、偏离 0.5 足够远才敢说；
  4. 结论以一句话进 prompt（「这个群里：句子短一点；少写长段」），不报数字。

为什么按特征而不是按原文：原文是无穷的，特征只有几十个桶，跨群、跨月都能累计，
而且**不会把某句话供成模板**。样本不够就什么都不说 —— 宁可不说，也别教错。
"""

from __future__ import annotations

import re
import time
from typing import Any

# 被嫌：上一条回复没接住（和 voice.py 的口径一致，另加"太长/答非所问"这类）
_NEG = (
    "说人话", "听不懂", "答非所问", "你在说什么", "别复读", "复读机",
    "闭嘴", "滚", "烦不烦", "没用", "重说", "太长", "废话", "没问这个",
    "有病", "神经病", "别恶心我",
)

# 接住：短消息里的肯定词（必须整句很短，"行不行"不能算）
_POS_SHORT = ("行", "嗯", "好", "对", "是", "可以", "谢谢", "牛", "6", "草", "+1", "支持", "哈哈")
# 接住：明显在顺着聊，长度不限
_POS_LONG = ("哈哈", "笑死", "确实", "有道理", "懂了", "明白了", "原来如此", "好耶", "有意思")

# 特征桶 → 进 prompt 的说法。「多X / 少X」要读得通顺。
_PHRASES = {
    "len:s": "句子短一点",
    "len:l": "写长段",
    "emoji:y": "带个表情",
    "emoji:n": "干说话不发表情",
    "ask:y": "结尾留个问题",
    "blunt:y": "直接说「不」",
    "multi:y": "拆成两三条发",
    # 这两个只允许出现在「少…」里：见 PASSIVE_ONLY
    "irony:y": "损两句",
    "pushback:y": "唱反调",
}

# 只测不推：反串和反驳**永远不推荐「多来点」**，只能被劝少。
# 为什么：贴吧那批模型学歪，就是因为在论坛语料上「损得准」被点赞奖励，
# 于是把「损」当成了默认语气。这里只让它知道「这个群吃不吃这套」，
# 开不开口由「对方先挑事 + 自己确实不爽」两个条件共同决定（counter_note）。
PASSIVE_ONLY = {"irony:y", "pushback:y"}

# 反串/玩梗腔调：出现这些，说明这句在阴阳而不是在陈述
_IRONY = (
    "典", "急了", "就这", "蚌埠住", "你说的都对", "绷不住", "差不多得了",
    "好家伙", "乐", "赢麻了", "遥遥领先", "孝", "多少有点", "不亏是",
)
# 反驳：明确在唱反调，而不是补充
_PUSHBACK = ("不同意", "不对吧", "恰恰相反", "我倒觉得", "未必", "反过来", "凭什么")

# 挑事：不一定带梗，但明显在找茬（被动授权的触发条件之一）
_PROVOKE = (
    "你行你上", "你懂个", "装什么", "少来这套", "别装了", "废物", "傻逼",
    "滚", "闭嘴", "什么玩意", "就你", "还在这",
)


_BLUNT_RE = re.compile(r"(?<![分特区类告级个性识])别|算了|随便|不去|不知道|不干")


def is_provocation(text: str) -> bool:
    """这句是不是**明确在找茬**（骂人、呛人、激将）——只判字面，不看情绪和关系。

    和 `counter_note` 里那三张表的分工：那边判「能不能顶」（宽，`_IRONY` 的玩梗腔也算），
    这边判「要不要给嘴仗用的词」（窄，只认 `_PROVOKE`）。阴阳词（典/急了/就这）走的是
    梗库的字面命中，不该再触发一次场景提示 —— 否则同一句会吃两份注入。
    """
    t = text or ""
    return any(w in t for w in _PROVOKE)


class StyleBook:
    """风格统计：读写在 Profiles，这里只管打桶、判读、出结论。"""

    def __init__(self, profiles, cfg: dict[str, Any] | None = None):
        self.profiles = profiles
        cfg = dict(cfg or {})
        self.enabled = bool(cfg.get("enable", True)) and profiles is not None
        self.min_samples = int(cfg.get("min_samples", 8) or 0)
        self.margin = float(cfg.get("margin", 0.12) or 0)
        self.top_n = int(cfg.get("top_n", 2) or 1)
        # 反串/反驳的「被动授权」开关：默认开，但只在两个条件同时成立时才给许可
        self.counter_on = bool(cfg.get("counter", True))
        self.counter_below = float(cfg.get("counter_below", -0.2))

    # ---- 打桶 ----

    @staticmethod
    def features(reply: str) -> list[str]:
        """一条回复的特征。故意只用几个粗桶：桶越细，每个桶的样本越少，越不可信。"""
        text = (reply or "").strip()
        if not text:
            return []
        body = text.replace("||", "")
        feats = []
        n = len(body)
        feats.append("len:s" if n <= 14 else "len:m" if n <= 45 else "len:l")
        feats.append("emoji:y" if "[emoji:" in text else "emoji:n")
        tail = body.rstrip("。！!~～… ")
        if tail.endswith(("?", "？")) or tail.endswith(("吗", "呢", "吧")):
            feats.append("ask:y")
        # 「别」要单独出现才算直接：「分别」「特别」「区别」不是拒绝
        if _BLUNT_RE.search(body):
            feats.append("blunt:y")
        if "||" in text:
            feats.append("multi:y")
        if any(w in body for w in _IRONY):
            feats.append("irony:y")
        if any(w in body for w in _PUSHBACK):
            feats.append("pushback:y")
        return feats

    # ---- 判读 ----

    @staticmethod
    def judge(next_text: str) -> str | None:
        """下一条人类消息说明上一条回复怎么样：hit / miss / None（看不出）。"""
        t = (next_text or "").strip()
        if not t:
            return None
        if any(w in t for w in _NEG):
            return "miss"
        if any(w in t for w in _POS_LONG):
            return "hit"
        core = t.strip("。！!~～… ")
        # 「行不行」里有「行」，但那是反问不是接住 —— 所以短句要整句对上，
        # 或者以「可以的」这种明确肯定开头
        if len(core) <= 8 and (core in _POS_SHORT
                               or any(core.startswith(w) for w in _POS_SHORT if len(w) >= 2)):
            return "hit"
        # 追问 = 被接住了（没接住的人不会接着问）
        if t.endswith(("?", "？")) and len(t) <= 30:
            return "hit"
        return None

    # ---- 记账 ----

    def observe(self, reply: str, next_text: str, now: float | None = None,
                weight: float = 1.0) -> str | None:
        """上一句回复 + 这一句人类消息 → 给每个特征记一笔。返回判定结果。

        `weight` 来自好感度（`Affinity.sample_weight`）：熟人的反馈更能代表这个群，
        不熟的人随口一句「哈哈」不该和它等价 —— 好感度是底座，统计在它上面加权。
        """
        if not self.enabled or not reply:
            return None
        verdict = self.judge(next_text)
        if not verdict:
            return None
        now = time.time() if now is None else float(now)
        try:
            for feat in self.features(reply):
                self.profiles.bump_style(feat, verdict == "hit", now, weight=weight)
        except Exception as exc:  # 统计坏了不能影响聊天
            print(f"[style] observe 失败: {exc}")
            return None
        return verdict

    # ---- 出结论 ----

    def ranking(self) -> list[dict]:
        if not self.enabled:
            return []
        try:
            rows = self.profiles.style_rows(self.min_samples)
        except Exception:
            return []
        out = []
        for r in rows:
            total = r["hits"] + r["misses"]
            # 拉普拉斯平滑：8 次里 7 次接住，也不会被当成 87% 的铁律
            score = (r["hits"] + 1) / (total + 2)
            out.append({**r, "score": round(score, 3)})
        out.sort(key=lambda r: r["score"], reverse=True)
        return out

    def prompt_note(self) -> str:
        """一句话进 prompt。样本不够 / 没拉开差距时返回空串 —— 不猜。"""
        rows = self.ranking()
        if not rows:
            return ""
        good = [
            r for r in rows
            if r["score"] >= 0.5 + self.margin
            and r["feature"] in _PHRASES
            and r["feature"] not in PASSIVE_ONLY  # 只测不推
        ]
        bad = [r for r in rows if r["score"] <= 0.5 - self.margin and r["feature"] in _PHRASES]
        lines = ["多" + _PHRASES[r["feature"]] for r in good[: self.top_n]]
        lines += ["少" + _PHRASES[r["feature"]] for r in bad[:1]]
        if not lines:
            return ""
        return (
            "（这个群里的实际反馈：" + "；".join(lines) +
            "。是观察不是规矩，别念出来，也别为了迎合硬凑。）"
        )

    # ---- 被动授权：损一句的许可证 ----

    def counter_note(self, question: str, valence: float = 0.0,
                     closeness: str = "normal", now: float | None = None) -> str:
        """「能不能顶一句」的许可，**以好感度为底座**。

        三个条件同时成立才发许可，缺一个就什么都不给：
          1. 对方这句本身带挑事/反串腔（不是它凭空觉得被冒犯）；
          2. 当前 valence 低于 counter_below（情绪系统判定它真的不爽）；
          3. **关系够近** —— 熟人之间损得起来，不熟的人阴阳就是找事。

        分档说话，而不是一句"可以怼"：
          - close（≥70）：可以损一句，一句话就够；
          - normal（40~70）：可以顶一句，但要给理由，不许损；
          - cold（<40）：不接这个茬，平淡带过 —— 这一档永远不给"损"的许可。
        """
        if not self.enabled or not self.counter_on:
            return ""
        if float(valence) > self.counter_below:
            return ""
        text = question or ""
        if not any(w in text for w in _IRONY + _PUSHBACK + _PROVOKE):
            return ""
        if closeness == "close":
            return (
                "（他这句在挑事/阴阳你，你们关系够近，损回去一句没事 —— 一句话就够；"
                "别解释、别升级、别扯身份外貌，也别连着追。）"
            )
        if closeness == "normal":
            return (
                "（他这句在挑事，但你们还没熟到能互损 —— 顶一句就行，"
                "说清你不同意的理由；别阴阳、别追着吵。）"
            )
        return (
            "（这个人跟你不熟，这句在挑事 —— 别接茬，平淡带过或者干脆不回；"
            "不熟的时候阴阳，就是你输。）"
        )

    def stats(self) -> dict:
        return {"enable": self.enabled, "rows": self.ranking(), "note": self.prompt_note()}
