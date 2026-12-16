"""触发判断：决定一条消息要不要搭理，以及是不是「指令型」触发。

为什么单独抽一个模块：触发规则越加越多（昵称、词表、正则、人设梗、指令词、概率档），
继续堆在 handle_event 里就既读不懂也没法单独测。

**这里全是最朴素的字符串匹配，零 token 消耗** —— 放心加规则。
真正花钱的是「命中之后调模型」那一步，所以规则尽量宽、把该搭理的都捞进来，
靠下游的预算和限频兜住频率就行。

支持的触发方式（都在 config.json 的 `trigger` 段里配）：

    nicknames         称呼：被 @，或者消息里出现昵称        —— 100% 触发
    nickname_anywhere 昵称「句中匹配」开关（默认开）：
                      「今天肥鱼在吗」这种不再漏掉；关掉就退回只剩「开头/@」
    command_prefixes  指令前缀（/ ! ！），打了就一定搭理    —— 100% 触发
    intent_words      指令型触发词：如「查行情」「复盘」
                      命中即触发，并**自动带上工具**（intent=True）—— 100% 触发
    hot_words         高概率词：如「白饭」，命中后按 chance.hot 掷骰子
    keywords          普通触发词表：命中后按 chance.keyword 掷骰子
    analysis_words    行情/新闻词（大涨、快讯、利好…）：命中后按 chance.analysis
                      掷骰子，中了就**带工具**主动去分析（intent=True, proactive=True）
    persona_keywords  人设梗词：按 chance.persona 掷骰子
    regex             正则规则：按 chance.regex 掷骰子

    ignore_users      忽略名单（QQ 号）：名单里的人说话一律不算触发。
                      给复读机器人/别的 bot 用 —— 它们整天把「大涨」「白饭」
                      这类词挂在嘴边，不拉黑就是一台 token 碎纸机。
                      ⚠ 但被 @ 和打了指令前缀仍然放行（见 match 里的顺序）。

    chance            掷骰子的概率档：
                      {"hot": 0.85, "keyword": 0.4, "analysis": 0.25,
                       "persona": 0.5, "regex": 0.4}

设计取舍：**@ 和叫昵称一定是 100%**，因为那是「用户明确在跟它说话」；
只有「顺口提到某个词」才做概率——免得群里聊到「白饭」它就每句都插一嘴。
概率是本地掷的，没中就当作没触发，一个 token 都不花。
"""

from __future__ import annotations

import random
import re


def _persona_words(text: str, key: str) -> list[str]:
    """从人格文件原文里摘出 `> <key>: 词1, 词2` 声明的词（保持顺序、去重）。

    分隔符：逗号/顿号优先；**只有在整行没有逗号顿号时**才退回按空格分，
    否则「吃 token」这种本身带空格的词会被拆成两个。
    """
    rx = re.compile(rf"^\s*>\s*{key}\s*[:：]\s*(.+)$", re.I | re.M)
    out: list[str] = []
    for m in rx.finditer(text or ""):
        body = m.group(1).strip()
        words = re.split(r"[,，、]+", body) if re.search(r"[,，、]", body) else re.split(r"\s+", body)
        for w in words:
            w = w.strip()
            if w and w not in out:
                out.append(w)
    return out


def parse_persona_triggers(text: str) -> list[str]:
    """人格文件里的 `> trigger-words:` 普通触发词。"""
    return _persona_words(text, "trigger-words?")


def parse_persona_hot_words(text: str) -> list[str]:
    """人格文件里的 `> hot-words:` 高概率触发词（如「白饭」）。"""
    return _persona_words(text, "hot-words?")


class TriggerResult:
    """一次匹配的结论。

    hit    —— 要不要搭理
    reason —— 命中的原因（中文，直接进日志，排查时一眼知道是哪条规则放的行）
    intent —— 是否「指令型」触发（如「查行情」）。为真时下游强制带上工具 schema。
    proactive —— 是否「主动行为」触发（如行情/新闻分析）。为真时下游走插话额度，
              避免热闹的行情群把 token 聊穿。
    chance —— 这条规则对应的触发概率（1.0 = 必中）。没中就记下概率便于排查。
    """

    __slots__ = ("hit", "reason", "intent", "proactive", "chance")

    def __init__(self, hit: bool = False, reason: str = "", intent: bool = False,
                 proactive: bool = False, chance: float = 1.0) -> None:
        self.hit = hit
        self.reason = reason
        self.intent = intent
        self.proactive = proactive
        self.chance = chance

    def __repr__(self) -> str:  # 测试里好看
        return (
            f"TriggerResult(hit={self.hit}, reason={self.reason!r}, "
            f"intent={self.intent}, proactive={self.proactive}, chance={self.chance})"
        )


DEFAULT_CHANCE = {"hot": 0.85, "keyword": 0.4, "analysis": 0.25, "persona": 0.5, "regex": 0.4}


class TriggerMatcher:
    """把 config 里的 trigger 段编译成一份可复用的匹配器。

    编译一次、反复用 —— 正则全部预编译，别每条消息现 compile。
    """

    def __init__(self, cfg: dict | None = None, persona_text: str = "") -> None:
        t = cfg or {}
        self.nicknames = [n for n in (t.get("nicknames") or []) if n]
        # 句中匹配默认开：昵称出现在句中被漏掉是最常见的「机器人不理我」投诉
        self.nickname_anywhere = bool(t.get("nickname_anywhere", True))
        self.prefixes = [p for p in (t.get("command_prefixes") or []) if p]
        self.keywords = [k for k in (t.get("keywords") or []) if k]
        # 词表在超过这个长度的消息里，只认「出现在句首」，避免长文里偶发命中
        self.keyword_max_len = int(t.get("keyword_max_len", 12))

        # 概率档：hot 高、keyword 中、persona/regex 居中。允许配置覆盖单档。
        self.chance = dict(DEFAULT_CHANCE)
        for k, v in (t.get("chance") or {}).items():
            try:
                self.chance[k] = float(v)
            except (TypeError, ValueError):
                continue

        self.regexes: list[tuple[str, re.Pattern]] = []
        for p in t.get("regex") or []:
            if not p:
                continue
            try:
                self.regexes.append((p, re.compile(p)))
            except re.error:
                # 配置里写错正则不能让机器人起不来，跳过并留痕
                self.regexes.append((p, None))

        # 人设梗词 = 配置里显式列的 + 人格文件声明的，合并去重
        persona_words = [w for w in (t.get("persona_keywords") or []) if w]
        persona_words += parse_persona_triggers(persona_text)
        self.persona_keywords: list[str] = []
        for w in persona_words:
            if w not in self.persona_keywords:
                self.persona_keywords.append(w)

        # 高概率词：配置 + 人格文件 `> hot-words:`。命中后按 chance.hot 掷骰子。
        self.hot_words: list[str] = []
        for w in [w for w in (t.get("hot_words") or []) if w] + parse_persona_hot_words(persona_text):
            if w not in self.hot_words:
                self.hot_words.append(w)

        # 行情/新闻词：群友转发行情、贴新闻时概率触发主动分析。
        # 注意这档**不做长度闸**——新闻常是整段长文，词在中间出现也算数；
        # 防误伤靠概率（默认 0.25，明显低于其他档）和下游的插话额度。
        self.analysis_words = [w for w in (t.get("analysis_words") or []) if w]

        # 忽略名单：统一转 str 存，省得配置里写数字、事件里是字符串时对不上。
        self.ignore_users = {str(u).strip() for u in (t.get("ignore_users") or []) if str(u).strip()}
        # 同行 bot 名单：平时说话/叫昵称/指令前缀一概忽略，只有明确 @ 我（at_me=True）才放行。
        self.bot_peers = {str(u).strip() for u in (t.get("bot_peers") or []) if str(u).strip()}

        # 指令词 -> 该指令下的一组说法。命中任意一个即 intent=True。
        self.intents: dict[str, list[str]] = {}
        for name, phrases in (t.get("intent_words") or {}).items():
            plist = [p for p in (phrases or []) if p]
            if plist:
                self.intents[name] = plist

    # ---- 单项判断 ----

    def _nickname_hit(self, text: str) -> bool:
        for n in self.nicknames:
            if f"@{n}" in text:
                return True
            if self.nickname_anywhere:
                if n in text:
                    return True
            elif text.startswith(n):
                return True
        return False

    def _phrase_hit(self, text: str, kw: str) -> bool:
        """词表命中：短消息里出现即可；长消息要求出现在句首。

        中文没有空格，纯子串匹配在长句里太容易误伤（「今天买了两条小鱼干」），
        所以加一道长度闸：只有「这条消息本身就不长」才允许句中出现。
        """
        if kw not in text:
            return False
        if len(text) <= self.keyword_max_len:
            return True
        stripped = text.lstrip()
        return stripped.startswith(kw) or f"@{kw}" in stripped

    def _maybe(self, text: str, kw: str, chance: float, reason: str, roll, intent: bool = False):
        """词命中后掷骰子。返回 TriggerResult；词根本没出现则返回 None。"""
        if not self._phrase_hit(text, kw):
            return None
        if chance >= 1.0 or roll() < chance:
            return TriggerResult(True, reason, intent=intent, chance=chance)
        return TriggerResult(False, f"{reason}（概率 {chance:g} 未中）", intent=intent, chance=chance)

    # ---- 总匹配 ----

    def match(self, text: str, at_me: bool = False, roll=None, user_id=None) -> TriggerResult:
        """判断一条消息要不要搭理。

        `roll` 是掷骰子的函数（默认 random.random），测试里传固定值即可确定性复现。
        `user_id` 是发言人 QQ 号，只用于 ignore_users 名单；不传就不做这层过滤。
        """
        text = text or ""
        roll = roll or random.random
        uid = str(user_id).strip() if user_id is not None else ""

        # 同行 bot：平时（叫昵称/关键词/指令前缀/顺口提到）一概忽略，避免抢话；
        # 只有对方明确 @ 我（at_me=True）时才放行，由上层限制连续互 @ 轮次防死循环。
        if uid and uid in self.bot_peers:
            if at_me:
                return TriggerResult(True, f"被同行 bot @ ({uid})", chance=1.0)
            return TriggerResult(False, f"同行 bot 忽略 {uid}")

        # 下面两种是「用户在明确跟它说话」，一律 100%，不掷骰子。
        # ⚠ 必须排在 ignore_users 之前：名单压的是「顺嘴提到」和「叫昵称」，
        # 真被 @ 或打了指令前缀（多半是真指令）照样要回，否则主人也喊不动它。
        if at_me:
            return TriggerResult(True, "被 @", chance=1.0)
        for p in self.prefixes:
            if text.lstrip().startswith(p):
                return TriggerResult(True, f"指令前缀 {p}", chance=1.0)

        # 忽略名单：复读机器人/别的 bot 整天把触发词挂在嘴边，不拉黑就是 token 碎纸机
        if uid and uid in self.ignore_users:
            return TriggerResult(False, f"忽略名单里的 {uid}")

        if self._nickname_hit(text):
            return TriggerResult(True, "叫了昵称", chance=1.0)

        # 指令词：用户明说要查东西，也 100%（漏了就变成「这功能没有」，体验损失更大）
        for name, phrases in self.intents.items():
            for ph in phrases:
                if self._phrase_hit(text, ph):
                    return TriggerResult(True, f"指令词[{name}]：{ph}", intent=True, chance=1.0)

        # 以下都是「顺口提到」，走概率
        for kw in self.hot_words:
            r = self._maybe(text, kw, self.chance["hot"], f"高概率词：{kw}", roll)
            if r is not None:
                return r
        for kw in self.keywords:
            r = self._maybe(text, kw, self.chance["keyword"], f"触发词：{kw}", roll)
            if r is not None:
                return r
        # 行情/新闻：整段子串匹配 + 低概率 + intent（带工具）+ proactive（走插话额度）
        for kw in self.analysis_words:
            if kw not in text:
                continue
            ch = self.chance["analysis"]
            if ch >= 1.0 or roll() < ch:
                return TriggerResult(True, f"行情/新闻词：{kw}", intent=True, proactive=True, chance=ch)
            return TriggerResult(False, f"行情/新闻词：{kw}（概率 {ch:g} 未中）", intent=True, proactive=True, chance=ch)
        for kw in self.persona_keywords:
            r = self._maybe(text, kw, self.chance["persona"], f"人设梗：{kw}", roll)
            if r is not None:
                return r
        for pattern, rx in self.regexes:
            if rx is None or not rx.search(text):
                continue
            ch = self.chance["regex"]
            if ch >= 1.0 or roll() < ch:
                return TriggerResult(True, f"正则：{pattern}", chance=ch)
            return TriggerResult(False, f"正则：{pattern}（概率 {ch:g} 未中）", chance=ch)
        return TriggerResult(False)

    # ---- 调试用：把当前生效的规则列出来 ----

    def describe(self) -> str:
        parts = [
            f"昵称={self.nicknames}（句中匹配={'开' if self.nickname_anywhere else '关'}，100%）",
            f"前缀={self.prefixes}（100%）",
            f"指令词={ {k: v for k, v in self.intents.items()} }（100%）",
            f"高概率词={self.hot_words}（{self.chance['hot']:g}）",
            f"触发词={self.keywords}（{self.chance['keyword']:g}）",
            f"行情/新闻词={self.analysis_words}（{self.chance['analysis']:g}，带工具+插话额度）",
            f"人设梗={self.persona_keywords}（{self.chance['persona']:g}）",
            f"正则={[p for p, _ in self.regexes]}（{self.chance['regex']:g}）",
            f"忽略名单={sorted(self.ignore_users)}（@ 和指令前缀除外）",
        ]
        return "；".join(parts)
