"""persona_router.py — 人格自适应 / 按人不同人格（设计文档 §10）。

两个新能力，共用一套「选人格」的纯逻辑：

① 人格自适应（§10.2）：AI 自己按**群氛围**在多个人格之间切 —— 群里在聊吃的、
   就偏「大肥鱼」，有人加班 emo 就偏「御姐」，聊学习/游戏就偏「少女」……
   信号来自配置里的关键词表，命中最多的人格胜出。

② 按人不同人格（§10.3）：**当前发言人是谁**决定这一轮用哪层人格 ——
   优先用 profiles.py 里给他存下的映射，没有就用他的**画像文本**推断；
   群里多人时，规则是「回复谁就用谁对应的性格，但群上下文仍共享、保持连贯」，
   并用 per-session hold 窗口避免同一场对话里人格来回抖。

模块划分：
  - `PersonaRouter`  纯逻辑：给定文本 → 选 key（无 I/O，可直接单测）
  - `load_persona_specs`  从 config.persona.variants 读各人格文件路径 + 显示名
  - `resolve_persona` / `resolve_group_persona`  编排：把 bot 的 profiles / hold
    状态接进来，返回 `{key, name, text, source}`（不碰 LLM、不发消息）

**硬内容禁令不受这里影响**：换的只是 L1「人格」那一层，`_system_prompt_full`
里 L2/L6 的硬边界是在人格之后追加的，任何人格都覆盖不掉（§10.5）。
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

from config import BASE_DIR

log = logging.getLogger("selfbot")


# 关键词 → 人格（config.persona_adaptive.signals 可覆盖/扩展）。
# 命中数最多的人格胜出；一个都没命中就不切（沿用全局默认人格）。
# 词条一律用**多字**：单字（题/吃/累/糖）在长文本里会被“话题/小吃/积累/血糖”
# 这种无关词命中，一次误判就写库，粘一个人四小时。旧的单字表实测把“话题”判成少女。
DEFAULT_SIGNALS: dict[str, list[str]] = {
    "dafeiyu": ["吃饭", "白饭", "饿了", "好饿", "请客", "外卖", "宵夜", "好吃", "干饭"],
    "yujie": ["好累", "累死", "加班", "失眠", "睡不着", "委屈", "难受", "生病",
              "压力", "emo", "心情不好"],
    "shaonv": ["学习", "作业", "考试", "题目", "问题", "游戏", "好奇", "为什么",
               "代码", "bug", "好耶"],
    "loli": ["可爱", "摸头", "零食", "糖果", "抱抱", "贴贴", "好萌"],
}

_NAME_RE = re.compile(r"^\s*>\s*persona-name\s*[:：]\s*(.*)$")
_KEEP_LINES = 40  # 只在文件头部找元信息，跟 persona_switch 插件一致


def _read_persona_text(path: Path) -> str:
    """读人格正文：剥掉 `>` 备注行（与 config.load_persona 同一套规矩）。"""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    kept = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(kept).strip()


def persona_name_of(path: Path, default: str) -> str:
    """从人格文件头部的 `> persona-name:` 备注行取显示名；没有就用 key。"""
    try:
        head = path.read_text(encoding="utf-8").splitlines()[:_KEEP_LINES]
    except OSError:
        return default
    for ln in head:
        m = _NAME_RE.match(ln)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return default


def load_persona_specs(cfg: dict[str, Any]) -> dict[str, dict]:
    """config.persona.variants → {key: {path, name}}；没登记 variants 就退回 persona.file。"""
    persona = cfg.get("persona") or {}
    variants = dict(persona.get("variants") or {})
    if not variants:
        fp = persona.get("file")
        if fp:
            variants = {"dafeiyu": fp}
    out: dict[str, dict] = {}
    for key, rel in variants.items():
        fp = Path(str(rel))
        if not fp.is_absolute():
            fp = BASE_DIR / fp
        if not fp.is_file():
            continue
        out[str(key)] = {"path": fp, "name": persona_name_of(fp, str(key))}
    return out


class PersonaRouter:
    """选人格的纯逻辑（无 I/O 依赖注入，文件正文按 mtime 缓存）。"""

    def __init__(self, cfg: dict[str, Any], specs: dict[str, dict], default_key: str):
        acfg = cfg.get("persona_adaptive") or {}
        self.specs = dict(specs)
        self.enabled = bool(acfg.get("enable", False))
        self.auto_switch = bool(acfg.get("auto_switch", True))
        self.per_user = bool(acfg.get("per_user", True))
        # 同一场对话里，同一个人的人格至少 hold 这么久不抖（分钟）
        self.hold_minutes = float(acfg.get("switch_min_interval_minutes", 30) or 0)
        # 存下来的「这人对应哪个人格」多久算过期、需要重新推断（分钟）
        self.pref_ttl_minutes = float(acfg.get("pref_ttl_minutes", 240) or 0)
        raw = acfg.get("signals")
        signals = raw if isinstance(raw, dict) and raw else DEFAULT_SIGNALS
        self.signals = {
            str(k): [str(w) for w in (v or []) if str(w).strip()]
            for k, v in signals.items()
            if str(k) in self.specs and v
        }
        dk = str(default_key or "").strip()
        self.default_key = dk if dk in self.specs else (next(iter(self.specs), dk))
        self._cache: dict[str, tuple[float, str]] = {}

    # ---- 基础 ----

    def has(self, key: str | None) -> bool:
        return bool(key) and str(key) in self.specs

    def text(self, key: str) -> str:
        """人格正文；按文件 mtime 缓存，改文件即刷新。"""
        spec = self.specs.get(str(key))
        if not spec:
            return ""
        path = spec["path"]
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return ""
        cached = self._cache.get(str(key))
        if cached and cached[0] == mtime:
            return cached[1]
        text = _read_persona_text(path)
        self._cache[str(key)] = (mtime, text)
        return text

    def name(self, key: str) -> str:
        spec = self.specs.get(str(key))
        return str(spec.get("name")) if spec else str(key)

    def payload(self, key: str, source: str = "") -> dict | None:
        text = self.text(key)
        if not text:
            return None
        return {"key": str(key), "name": self.name(key), "text": text, "source": source}

    # ---- 选人格 ----

    def infer(self, *texts: str) -> str | None:
        """按关键词命中数选人格；一个都没命中返回 None（不切）。"""
        blob = "\n".join(t for t in texts if t)
        if not blob:
            return None
        best_key, best_score = None, 0
        for key, words in self.signals.items():
            score = 0
            for w in words:
                score += blob.count(w)
            if score > best_score:
                best_key, best_score = key, score
        return best_key  # best_score==0 时为 None

    def pick_for_user(
        self,
        *,
        explicit_key: str | None = None,
        explicit_age: float | None = None,
        explicit_source: str = "",
        profile_text: str = "",
        recent_text: str = "",
    ) -> str | None:
        """按人挑人格：用户手动的选择（永不过期）→ TTL 内的自动映射 → 画像推断 → 兜底。"""
        if self.has(explicit_key):
            # `manual` 是用户自己用 /切换性格 定的：除非他改，否则一直有效。
            # 自动推断（auto）才吃 TTL，免得一次关键词误判把人钉死。
            if str(explicit_source) == "manual":
                return str(explicit_key)
            fresh = (explicit_age is None) or (explicit_age < self.pref_ttl_minutes * 60)
            if fresh:
                return str(explicit_key)
        # 先看**这一句**，再看画像：画像六百字，任何词都可能被蹭到，
        # 只配当兜底，不能盖过当前发言。
        inferred = self.infer(recent_text) or self.infer(profile_text)
        if inferred:
            return inferred
        return str(explicit_key) if self.has(explicit_key) else None

    def pick_for_group(self, group_text: str) -> str | None:
        """按群氛围挑人格（不能切或没信号时返回 None）。"""
        if not self.auto_switch:
            return None
        return self.infer(group_text)


# ---------------------------------------------------------------- 编排（给 bot 用）


def _group_vibe_text(bot, session: str) -> str:
    """群氛围文本：优先用旁听窗口里最近没人点它也听到的话。"""
    if not getattr(bot, "group_listen_on", False):
        return ""
    hist = getattr(bot, "history", None)
    if hist is None:
        return ""
    try:
        window = float(getattr(bot, "group_listen_window_min", 30.0) or 30.0)
        key_fn = getattr(bot, "_listen_key", None)
        listen_key = key_fn(session) if callable(key_fn) else f"{session}~listen"
        lines = hist.tail(listen_key, time.time() - window * 60)
    except Exception:
        return ""
    return "\n".join(lines[-20:])


def _hold(bot) -> dict:
    hold = getattr(bot, "_persona_hold", None)
    if hold is None:
        hold = {}
        try:
            bot._persona_hold = hold
        except Exception:
            pass
    return hold


def resolve_persona(bot, event: dict, question: str, session: str, *, router, now: float | None = None) -> dict | None:
    """给「这一轮回复」定人格：返回 {key,name,text,source} 或 None（沿用全局默认）。

    规则（§10.3）：
      - 用户自己用 /切换性格 定的（source=manual）：**最高优先级、永不过期**，
        只对他自己生效，私聊和群聊都一样 —— 他一开口就用，不受 hold 影响。
      - 私聊：没有手动选择时以对方为准（自动映射 → 画像推断）。
      - 群聊：先按**当前发言人**挑（这就是「按人不同人格」的落点）；
        他没有任何信号时，才退回**群氛围**（人格自适应）。
      - hold 窗口内的同一个人不重复挑，避免一场对话里人格来回抖。
    只挑 L1 人格层，不碰任何权限/硬边界。
    """
    if router is None or not getattr(router, "enabled", False):
        return None
    qq = str(event.get("user_id") or "")
    is_group = event.get("message_type") == "group"
    now = time.time() if now is None else now

    profiles = getattr(bot, "profiles", None)
    profile_text, explicit, explicit_age, explicit_source = "", None, None, ""
    if profiles is not None and qq:
        try:
            profile_text = profiles.get_persona(qq) or ""
        except Exception:
            profile_text = ""
        try:
            st = profiles.get_persona_state("user", qq)
            if st:
                explicit, explicit_age, explicit_source = st[0], now - st[1], st[2]
        except Exception:
            explicit, explicit_age, explicit_source = None, None, ""
        # 手动选择要在 hold 之前：刚 /切换性格 完，下一句就得是新人格，
        # 不能被上一轮 30 分钟的 hold 拖回去。
        if explicit_source == "manual" and router.has(explicit):
            return router.payload(explicit, source="manual")

    hold = _hold(bot)
    hold_key = f"{session}:{qq}"
    prev = hold.get(hold_key)
    if prev and (now - prev[0]) < router.hold_minutes * 60 and router.has(prev[1]):
        return router.payload(prev[1], source="hold")

    key, source = None, ""
    if getattr(router, "per_user", True):
        key = router.pick_for_user(
            explicit_key=explicit, explicit_age=explicit_age,
            explicit_source=explicit_source,
            profile_text=profile_text, recent_text=question or "",
        )
        source = "user"
    if key is None and is_group:
        key = router.pick_for_group(_group_vibe_text(bot, session))
        source = "group"
    if key is None:
        return None

    hold[hold_key] = (now, key)
    # 轻量清理：hold 表按 (会话:人) 记，长期运行会长大；超阈值时只留最近的一批。
    if len(hold) > 1000:
        for k, _v in sorted(hold.items(), key=lambda kv: kv[1][0])[: len(hold) - 500]:
            hold.pop(k, None)
    # 把推断出来的「这人 → 人格」记下来：重启后延续，也是一种可审计的状态
    if profiles is not None:
        try:
            if source == "user" and qq and str(key) != str(explicit or ""):
                profiles.set_persona_state("user", qq, key, "auto")
        except Exception:
            pass
    payload = router.payload(key, source=source)
    if payload:
        log.debug("人格自适应：%s → %s（%s）", session, payload["key"], source)
    return payload


def resolve_group_persona(bot, session: str, *, router, now: float | None = None) -> dict | None:
    """主动搭话用：群里冷场时按群氛围挑一层人格（按人规则在冷场时无对象，故只用氛围）。"""
    if router is None or not getattr(router, "enabled", False):
        return None
    key = router.pick_for_group(_group_vibe_text(bot, session))
    if key is None:
        return None
    return router.payload(key, source="group")
